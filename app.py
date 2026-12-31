import asyncio
import io
import json
import logging
import math
import os
import shutil
import signal
import tempfile
import time
import zipfile
import zlib
from array import array
from collections.abc import Callable
from pathlib import Path
from typing import IO, NamedTuple, TypeVar
from xml.parsers import expat
from xml.sax.saxutils import escape, quoteattr

from aiohttp import BodyPartReader, MultipartReader, web
from aiohttp.http_exceptions import BadHttpMessage


T = TypeVar("T")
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
THREEMF_FALSE_VALUES = {"0", "false"}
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
    "item": ("objectid", "transform", "p:path"),
    "config": (),
    "volume": ("firstid", "lastid"),
    "metadata": ("name", "type", "key", "value"),
}
MAX_3MF_COMPONENT_DEPTH = 10
MAX_3MF_OBJECT_ENTRIES: int = 10_000
MAX_3MF_PLACED_OBJECTS: int = 50
MAX_PART_HEIGHT_DIFFERENCE_MM: float = 0.01
MILLIMETERS_PER_UNIT: dict[str, float] = {
    "micron": 0.001,
    "millimeter": 1,
    "centimeter": 10,
    "inch": 25.4,
    "foot": 304.8,
    "meter": 1000,
}
IDENTITY_TRANSFORM: tuple[float, ...] = (1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0)
OBJECTS_INFO_MARKER = b"\n; objects_info = "
INVALID_3MF_ERRORS = (
    zipfile.BadZipFile,
    zlib.error,
    expat.ExpatError,
    EOFError,
    LookupError,
    RuntimeError,
    ValueError,
)
MODEL_ERROR_MESSAGES = (
    "Loading of a model file failed.",
    "The supplied file couldn't be read because it's empty",
    "All objects are outside of the print volume.",
    "No layers were detected. You might want to repair your STL file(s) or check their size or thickness and retry.",
    "The print is empty. The model is not printable with current print settings.",
    "There is an object with no extrusions in the first layer.",
    "The 3MF file does not contain a valid mesh.",
)
PATH_CONFLICT_MESSAGE: bytes = b"gcode path conflicts found"
RAISED_PARTS_MESSAGE: str = (
    "The 3MF has an assembly with parts at different heights, which would all be dropped to the bed. "
    "Combine its parts into one mesh and try again."
)
SLICE_SEMAPHORE_KEY = web.AppKey("slice_semaphore", asyncio.Semaphore)


def json_error(status: int, message: str, *, close: bool = False) -> web.Response:
    response = web.json_response({"error": message}, status=status)
    if close:
        response.force_close()
    return response


def read_stderr_tail(stderr_path: Path) -> str:
    detail = stderr_path.read_bytes()[-2048:].decode("utf-8", errors="replace").strip()
    return detail.replace(str(stderr_path.parent), "<workdir>")


def slicer_failure(status: int, message: str, returncode: int | None, stderr_path: Path) -> web.Response:
    # %r keeps untrusted slicer output on one log line.
    LOGGER.error("%s returncode=%s stderr=%r", message, returncode, read_stderr_tail(stderr_path))
    return json_error(status, message)


def slicer_error(message: str, returncode: int | None, stderr_path: Path) -> web.Response:
    detail = read_stderr_tail(stderr_path)
    for model_error in MODEL_ERROR_MESSAGES:
        if model_error in detail:
            LOGGER.info("PrusaSlicer rejected the model. returncode=%s stderr=%r", returncode, detail)
            return json_error(422, f"PrusaSlicer rejected the model: {detail[-1200:]}")
    return slicer_failure(502, message, returncode, stderr_path)


class RaisedPartsError(Exception):
    """An assembly has parts at different heights, which PrusaSlicer would all drop to the bed."""


def parse_transform(text: str) -> tuple[float, ...]:
    values = tuple(float(value) for value in text.split())
    if len(values) != len(IDENTITY_TRANSFORM):
        # PrusaSlicer ignores incomplete transforms too.
        return IDENTITY_TRANSFORM
    return values


class HeightFormula(NamedTuple):
    """Gives the height of a point above the bed: x * x_factor + y * y_factor + z * z_factor + offset."""

    x_factor: float
    y_factor: float
    z_factor: float
    offset: float

    def before(self, transform: tuple[float, ...]) -> "HeightFormula":
        """Returns the formula for points that the transform still has to be applied to."""
        factors: list[float] = []
        for row in range(0, len(transform), 3):
            x, y, z = transform[row : row + 3]
            factors.append(x * self.x_factor + y * self.y_factor + z * self.z_factor)
        return HeightFormula(factors[0], factors[1], factors[2], factors[3] + self.offset)


class PlacedObjects:
    """Tracks the objects a 3MF places on the bed, as PrusaSlicer does: one per mesh, not per assembly."""

    def __init__(self) -> None:
        self.model_path = ""
        self.object_key = ("", "")
        self.entry_count = 0
        self.millimeters_per_unit = 1.0
        self.vertices: dict[tuple[str, str], array[float]] = {}
        self.components: dict[tuple[str, str], list[tuple[tuple[str, str], tuple[float, ...]]]] = {}
        self.items: list[tuple[tuple[str, str], tuple[float, ...]]] = []

    def add_element(self, tag: str, attributes: dict[str, str]) -> None:
        if tag == "vertex":
            self._add_vertex(attributes)
            return
        if tag == "model":
            self.millimeters_per_unit = MILLIMETERS_PER_UNIT.get(attributes.get("unit", ""), 1)
            return
        if tag not in ("object", "component", "item"):
            return
        self.entry_count += 1
        if self.entry_count > MAX_3MF_OBJECT_ENTRIES:
            raise ValueError("It contains too many objects, components, and build items")
        if tag == "object":
            self.object_key = (self.model_path, attributes.get("id", ""))
            return

        path = attributes.get("p:path") or self.model_path
        referenced_key = (path, attributes.get("objectid", ""))
        transform = parse_transform(attributes.get("transform", ""))
        if tag == "component":
            self.components.setdefault(self.object_key, []).append((referenced_key, transform))
        else:
            self.items.append((referenced_key, transform))

    def _add_vertex(self, attributes: dict[str, str]) -> None:
        x = float(attributes.get("x", 0))
        y = float(attributes.get("y", 0))
        z = float(attributes.get("z", 0))
        if self.object_key not in self.vertices:
            self.vertices[self.object_key] = array("f")
        self.vertices[self.object_key].extend((x, y, z))

    def count(self) -> int:
        counts: dict[tuple[str, str], int] = {}
        total = 0
        for key, _ in self.items:
            total += self._count_object(key, counts, 1)
        if total > MAX_3MF_PLACED_OBJECTS:
            raise ValueError("It places too many objects on the bed")
        return total

    def _count_object(self, key: tuple[str, str], counts: dict[tuple[str, str], int], depth: int) -> int:
        if depth > MAX_3MF_COMPONENT_DEPTH:
            raise ValueError("Components are nested too deeply")
        if key not in self.components:
            return 1
        if key not in counts:
            total = 0
            for component_key, _ in self.components[key]:
                total += self._count_object(component_key, counts, depth + 1)
            counts[key] = total
        return counts[key]

    def reject_raised_parts(self, deadline: float) -> None:
        """Expects count() to have limited the number of parts first."""
        tolerance = MAX_PART_HEIGHT_DIFFERENCE_MM / self.millimeters_per_unit
        for key, transform in self.items:
            if key not in self.components:
                continue
            height = HeightFormula(0, 0, 1, 0).before(transform)
            lowest_points: list[float] = []
            self._collect_lowest_points(key, height, lowest_points, deadline)
            if lowest_points and max(lowest_points) - min(lowest_points) > tolerance:
                raise RaisedPartsError

    def _collect_lowest_points(
        self, key: tuple[str, str], height: HeightFormula, lowest_points: list[float], deadline: float
    ) -> None:
        for component_key, transform in self.components.get(key, []):
            self._collect_lowest_points(component_key, height.before(transform), lowest_points, deadline)
        if key in self.components or key not in self.vertices:
            return

        if time.monotonic() > deadline:
            raise ValueError("Reading it exceeded the time limit")
        vertices = self.vertices[key]
        lowest_point = math.inf
        for index in range(0, len(vertices), 3):
            x, y, z = vertices[index : index + 3]
            lowest_point = min(lowest_point, x * height.x_factor + y * height.y_factor + z * height.z_factor)
        lowest_points.append(lowest_point + height.offset)


def count_sliced_objects(gcode: bytes) -> int:
    start = gcode.index(OBJECTS_INFO_MARKER) + len(OBJECTS_INFO_MARKER)
    end = gcode.index(b"\n", start)
    objects = json.loads(gcode[start:end])["objects"]
    if not isinstance(objects, list):
        raise TypeError("objects_info does not contain a list of objects")
    return len(objects)


def write_geometry_xml(source: IO[bytes], target: IO[bytes], placed_objects: PlacedObjects, deadline: float) -> None:
    kept_elements: list[bool] = []
    in_version = False

    def start_element(tag: str, attributes: dict[str, str]) -> None:
        nonlocal in_version
        in_version = tag == "metadata" and attributes.get("name") == THREEMF_VERSION_METADATA
        keep = tag in THREEMF_ALLOWED_ATTRIBUTES
        if tag == "metadata":
            keep = in_version or attributes.get("key") in THREEMF_VOLUME_TYPE_KEYS
        if tag == "item":
            # PrusaSlicer would include unprintable items when centering. Kept items lose the attribute,
            # because PrusaSlicer only reads it as a number and would skip "true".
            printable = attributes.get("printable", "1").strip().lower()
            keep = printable not in THREEMF_FALSE_VALUES
        kept_elements.append(keep)
        if not keep:
            return

        placed_objects.add_element(tag, attributes)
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


def write_geometry_3mf(source_path: Path, target_path: Path) -> int:
    placed_objects = PlacedObjects()
    deadline = time.monotonic() + THREEMF_TIMEOUT_SECONDS
    source_size = source_path.stat().st_size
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
            # Seeking there would raise OSError, which is reported as a server error.
            if not 0 <= entry.header_offset < source_size:
                raise zipfile.BadZipFile("File offset is outside the archive")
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
                placed_objects.model_path = f"/{name}"
                write_geometry_xml(source_file, buffered_target, placed_objects, deadline)
    placed_object_count = placed_objects.count()
    placed_objects.reject_raised_parts(deadline)
    return placed_object_count


async def run_in_thread(function: Callable[..., T], *arguments: object) -> T:
    task = asyncio.create_task(asyncio.to_thread(function, *arguments))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Threads cannot be cancelled, so wait before the slicer slot is released.
        await asyncio.gather(task, return_exceptions=True)
        raise


class SliceRequestError(Exception):
    """Ends a slice request early with the given error response."""

    def __init__(self, response: web.Response) -> None:
        super().__init__(response.status)
        self.response = response


class Upload(NamedTuple):
    multipart: MultipartReader
    part: BodyPartReader
    extension: str
    deadline: float


class Workspace(NamedTuple):
    work_dir: Path
    home_dir: Path
    temp_files_dir: Path
    config_dir: Path
    output_path: Path
    stdout_path: Path
    stderr_path: Path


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
    except SliceRequestError as error:
        return error.response
    finally:
        semaphore.release()


async def open_upload(request: web.Request) -> Upload:
    deadline = asyncio.get_running_loop().time() + UPLOAD_TIMEOUT_SECONDS
    try:
        async with asyncio.timeout_at(deadline):
            multipart = await request.multipart()
            part = await multipart.next()
    except TimeoutError as error:
        raise SliceRequestError(json_error(408, UPLOAD_TIMEOUT_MESSAGE, close=True)) from error
    except (AssertionError, ValueError, BadHttpMessage, web.HTTPBadRequest) as error:
        raise SliceRequestError(json_error(400, "Malformed multipart request.", close=True)) from error

    if not isinstance(part, BodyPartReader) or part.name != "file" or not part.filename:
        raise SliceRequestError(json_error(400, "Provide one uploaded file in the 'file' field."))

    extension = Path(part.filename).suffix.lower()
    if extension not in {".stl", ".3mf"}:
        raise SliceRequestError(json_error(415, "Only .stl and .3mf files are supported."))
    return Upload(multipart, part, extension, deadline)


async def save_upload(upload: Upload, target_path: Path) -> None:
    upload_size = 0
    try:
        async with asyncio.timeout_at(upload.deadline):
            with target_path.open("wb") as target:
                while True:
                    chunk = await upload.part.read_chunk(CHUNK_SIZE)
                    if not chunk:
                        break
                    upload_size += len(chunk)
                    if upload_size > MAX_UPLOAD_BYTES:
                        raise SliceRequestError(json_error(413, "Upload exceeds the 25 MiB file limit.", close=True))
                    target.write(chunk)

            if upload_size == 0:
                raise SliceRequestError(json_error(400, "The uploaded file is empty."))

            extra_part = await upload.multipart.next()
    except TimeoutError as error:
        raise SliceRequestError(json_error(408, UPLOAD_TIMEOUT_MESSAGE, close=True)) from error
    except (AssertionError, ValueError, BadHttpMessage, web.HTTPBadRequest) as error:
        raise SliceRequestError(json_error(400, "Malformed multipart request.", close=True)) from error

    if extra_part is not None:
        raise SliceRequestError(json_error(400, "Provide exactly one uploaded file in the 'file' field.", close=True))


def create_workspace(work_dir: Path) -> Workspace:
    workspace = Workspace(
        work_dir=work_dir,
        home_dir=work_dir / "home",
        temp_files_dir=work_dir / "tmp",
        config_dir=work_dir / "config",
        output_path=work_dir / "result.gcode",
        stdout_path=work_dir / "slicer.stdout",
        stderr_path=work_dir / "slicer.stderr",
    )
    (workspace.home_dir / ".cache").mkdir(parents=True, mode=0o700)
    (workspace.home_dir / ".config").mkdir(mode=0o700)
    workspace.temp_files_dir.mkdir(mode=0o700)
    vendor_dir = workspace.config_dir / "vendor"
    vendor_dir.mkdir(parents=True, mode=0o700)
    shutil.copyfile(APP_CONFIG_TEMPLATE, workspace.config_dir / "PrusaSlicer.ini")
    for suffix in ("ini", "idx"):
        shutil.copyfile(
            PROFILE_BUNDLE_DIR / f"PrusaResearch.{suffix}",
            vendor_dir / f"PrusaResearch.{suffix}",
        )
    return workspace


async def reduce_3mf(source_path: Path, target_path: Path) -> int:
    try:
        return await run_in_thread(write_geometry_3mf, source_path, target_path)
    except INVALID_3MF_ERRORS as error:
        raise SliceRequestError(json_error(400, f"Invalid 3MF file: {error}.")) from error
    except RaisedPartsError as error:
        raise SliceRequestError(json_error(422, RAISED_PARTS_MESSAGE)) from error


def slicer_command(workspace: Workspace, input_path: Path) -> list[str]:
    return [
        SLICER_COMMAND,
        "--datadir",
        str(workspace.config_dir),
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
        str(workspace.output_path),
        str(input_path),
    ]


def slicer_environment(workspace: Workspace) -> dict[str, str]:
    return {
        "HOME": str(workspace.home_dir),
        "TMPDIR": str(workspace.temp_files_dir),
        "XDG_CACHE_HOME": str(workspace.home_dir / ".cache"),
        "XDG_CONFIG_HOME": str(workspace.home_dir / ".config"),
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }


async def terminate_slicer(process: asyncio.subprocess.Process) -> None:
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


async def run_slicer(workspace: Workspace, input_path: Path) -> int | None:
    try:
        with workspace.stdout_path.open("wb") as stdout_file, workspace.stderr_path.open("wb") as stderr_file:
            process = await asyncio.create_subprocess_exec(
                *slicer_command(workspace, input_path),
                cwd=workspace.work_dir,
                env=slicer_environment(workspace),
                stdout=stdout_file,
                stderr=stderr_file,
                start_new_session=True,
            )
            try:
                await asyncio.wait_for(process.wait(), timeout=SLICE_TIMEOUT_SECONDS)
            except TimeoutError as error:
                await terminate_slicer(process)
                response = slicer_failure(
                    504,
                    "Slicing exceeded the 180 second time limit.",
                    process.returncode,
                    workspace.stderr_path,
                )
                raise SliceRequestError(response) from error
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
    except FileNotFoundError as error:
        LOGGER.exception("PrusaSlicer executable was not found")
        raise SliceRequestError(json_error(503, "PrusaSlicer is unavailable.")) from error
    return process.returncode


def check_slicer_exit(workspace: Workspace, returncode: int | None) -> None:
    # PrusaSlicer 2.9.2 crashes after it reports objects that print into each other.
    if returncode == -signal.SIGSEGV and PATH_CONFLICT_MESSAGE in workspace.stdout_path.read_bytes():
        LOGGER.info("PrusaSlicer crashed on overlapping objects")
        raise SliceRequestError(
            json_error(422, "Objects overlap on the print bed. Move them apart or combine them into one mesh.")
        )

    if returncode != 0:
        raise SliceRequestError(
            slicer_error("PrusaSlicer failed to slice the uploaded model.", returncode, workspace.stderr_path)
        )


def read_gcode(workspace: Workspace, returncode: int | None) -> bytes:
    if not workspace.output_path.is_file():
        raise SliceRequestError(
            slicer_error("PrusaSlicer completed without producing G-code.", returncode, workspace.stderr_path)
        )

    output_size = workspace.output_path.stat().st_size
    if output_size == 0:
        raise SliceRequestError(
            slicer_failure(502, "PrusaSlicer produced an empty G-code file.", returncode, workspace.stderr_path)
        )
    if output_size > MAX_OUTPUT_BYTES:
        raise SliceRequestError(
            slicer_failure(502, "Generated G-code exceeds the 100 MiB output limit.", returncode, workspace.stderr_path)
        )
    return workspace.output_path.read_bytes()


def check_object_count(gcode: bytes, placed_object_count: int) -> None:
    try:
        sliced_object_count = count_sliced_objects(gcode)
    except (KeyError, TypeError, ValueError) as error:
        LOGGER.exception("PrusaSlicer produced unexpected G-code")
        raise SliceRequestError(json_error(502, "PrusaSlicer produced unexpected G-code.")) from error
    if sliced_object_count < placed_object_count:
        raise SliceRequestError(
            json_error(422, f"Only {sliced_object_count} of {placed_object_count} objects fit on the print bed.")
        )


async def _slice_model(request: web.Request) -> web.Response:
    upload = await open_upload(request)
    try:
        with tempfile.TemporaryDirectory(prefix="slice-", dir=WORK_DIR) as temp_dir:
            workspace = create_workspace(Path(temp_dir))
            input_path = workspace.work_dir / f"model{upload.extension}"
            await save_upload(upload, input_path)

            placed_object_count = 1
            if upload.extension == ".3mf":
                geometry_path = workspace.work_dir / "geometry.3mf"
                placed_object_count = await reduce_3mf(input_path, geometry_path)
                input_path = geometry_path

            returncode = await run_slicer(workspace, input_path)
            check_slicer_exit(workspace, returncode)
            gcode = read_gcode(workspace, returncode)
            check_object_count(gcode, placed_object_count)

            return web.Response(
                body=gcode,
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
    web.run_app(create_app(), host="0.0.0.0", port=8080, access_log=None, handler_cancellation=True)


if __name__ == "__main__":
    main()

import asyncio
import logging
import os
import shutil
import signal
import tempfile
from pathlib import Path

from aiohttp import BodyPartReader, web
from aiohttp.http_exceptions import BadHttpMessage


LOGGER = logging.getLogger("slicer")
SLICER_COMMAND = "prusa-slicer"
PRINTER_PROFILE = "Original Prusa MK4 0.4 nozzle"
PRINT_PROFILE = "0.15mm SPEED @MK4 0.4"
MATERIAL_PROFILE = "Prusament PLA @PG"
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_UPLOAD_BYTES + 64 * 1024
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

# PrintMyParts PrusaSlicer service

An internal-only HTTP service that converts STL and 3MF uploads to G-code for
the Original Prusa MK4. It runs PrusaSlicer in a separate, unprivileged
container and always uses the PrusaSlicer 2.9.2 MK4 `0.15mm SPEED` preset and
its default infill settings. Callers cannot override slicer settings.

## API

- `GET /healthz` returns `200 {"status":"ok"}`.
- `POST /v1/slice` accepts one `multipart/form-data` part named `file`. The
  filename must end in `.stl` or `.3mf`; the file limit is 25 MiB. A successful
  response is G-code bytes with `Content-Type: application/octet-stream`.
- 3MF files are reduced to their geometry before slicing. Embedded settings,
  custom G-code, object names, and painted features are discarded; modifier and
  negative volumes keep their type. Unpacked contents are limited to 256 MiB.
- Errors are JSON with a useful `error` message. Invalid uploads return 400,
  uploads that take over 30 seconds 408, missing `Content-Length` 411,
  unsupported formats 415, oversized uploads 413, processing
  failures 500/502, a busy or unavailable service 503, and slice timeouts 504.

Example:

```sh
curl -fS \
  -F 'file=@part.stl;type=model/stl' \
  http://slicer:8080/v1/slice \
  -o part.gcode
```

## Build and internal deployment

```sh
docker compose build slicer
docker compose up -d slicer
```

The Compose service has no published host port and is attached only to an
internal Docker network. Attach the API service to `slicer-private` in the
same Compose project and call `http://slicer:8080`. Do not add a public port
mapping. If using another orchestrator, use a private service/network and
retain the resource, read-only filesystem, non-root, and capability settings
from `docker-compose.yml`.

The container has a read-only root filesystem, no Linux capabilities, no
privilege escalation, and bounded `/tmp` and working storage. Each request is
isolated in a temporary directory. The slicer runs with at most two threads,
one slice is accepted at a time, and each slice is terminated after three
minutes. Reading a 3MF is limited to 60 seconds, and 3MFs with a DOCTYPE or
abnormally large or nested XML are rejected. The service has no database, Redis, Docker socket, host mounts, or
application credentials. Treat STL and 3MF data as untrusted: do not expose
this unauthenticated service outside a private, trusted network.

## Version and profile

The image installs Debian Trixie's exact `prusa-slicer=2.9.2+dfsg-1` package.
The package supplies the matching Prusa Research configuration bundle. The
service copies that bundle into a fresh per-request data directory, seeds the
app config with the installed MK4 0.4 variant, and selects
`Original Prusa MK4 0.4 nozzle`, `0.15mm SPEED @MK4 0.4`, and the MK4-compatible
`Prusament PLA @PG` material profile.
It does not set infill values, so the pinned Prusa print preset's defaults
remain in effect. It disables the MK4 preset's binary G-code so that responses
are plain-text G-code. The Docker build runs an actual sample slice and checks
the resolved printer, print, and material presets; PrusaSlicer rejects missing or incompatible printer
and material profiles during that slice.

## Development

Run the unit tests in the built image (Docker must be available):

```sh
docker build -t printmyparts-slicer .
docker run --rm --network none --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m \
  --tmpfs /work:rw,noexec,nosuid,size=512m,uid=10001,gid=10001,mode=0700 \
  --mount "type=bind,src=$PWD/tests,dst=/tests,readonly" \
  printmyparts-slicer \
  python -m unittest discover -s /tests -v
```

The image build itself verifies the slicer package version, profile
availability, and a real command-line slice.

## Licensing

See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for PrusaSlicer's license
and source information.

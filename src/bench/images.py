"""Container image-size measurement per engine profile (D-01).

The image-size row is the single most visually damning entry the benchmark
table can show: a chromium-bearing image is dramatically larger than a plain
httpx/BeautifulSoup one, and Phase 6's compose-profile split (OPS-06) exists
specifically so a reviewer's default `docker compose up` never pays that
weight. This module's whole job is to make that difference a MEASURED
number, not a remembered or estimated one -- `measure_image_size` never
returns a literal figure it did not just build and inspect via the real
Docker CLI.

**Phase 6 has not yet written this project's Dockerfiles.** `Dockerfile` /
`Dockerfile.playwright` do not exist in this repo as of Phase 1 -- that is
explicitly Phase 6's scope (OPS-01, OPS-06), not this plan's. Calling
`measure_image_size` before Phase 6 lands therefore correctly returns
`NotMeasured` (the build step fails because there is nothing at the expected
Dockerfile path yet) rather than raising or fabricating a number. This is
the documented, expected outcome for a Phase 1 run of this module -- exactly
what "if a specific docker build step fails, record that row as
not-measured with the error" means in practice (per this plan's own Task 3
action text).

Do not estimate an image size here, and do not hardcode any remembered
figure in this module or its docstrings: an estimated number in a table of
measured numbers poisons the row a reviewer is most likely to spot-check
first.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from src.bench.runner import NotMeasured

_REPO_ROOT = Path(__file__).resolve().parents[2]

# Phase 6 (OPS-06) owns creating these files -- Playwright lives in a
# separate compose profile/Dockerfile so the default image stays lean.
# Phase 1 wires the measurement here; Phase 6 supplies the files it
# eventually measures.
_PROFILE_DOCKERFILES: dict[str, str] = {
    "httpx": "Dockerfile",
    "playwright": "Dockerfile.playwright",
}

_BUILD_TIMEOUT_S = 900.0
_STDERR_TAIL_LIMIT = 500


def measure_image_size(profile: str) -> float | NotMeasured:
    """Build `profile`'s image via the `docker` CLI and return its size in MB.

    Returns `NotMeasured(reason)` -- never `0`, never a raised exception for
    an ordinary tooling/build failure -- when: the `docker` CLI is not on
    PATH, `profile` has no known Dockerfile mapping, the mapped Dockerfile
    does not exist on disk, `docker build` fails or times out, or
    `docker image inspect` fails, times out, or returns a non-numeric size.
    """
    if shutil.which("docker") is None:
        return NotMeasured("docker CLI not found on PATH")

    dockerfile_name = _PROFILE_DOCKERFILES.get(profile)
    if dockerfile_name is None:
        return NotMeasured(
            f"no known Dockerfile mapping for profile {profile!r} "
            f"(known profiles: {sorted(_PROFILE_DOCKERFILES)})"
        )

    dockerfile = _REPO_ROOT / dockerfile_name
    if not dockerfile.exists():
        return NotMeasured(
            f"Dockerfile not found for profile {profile!r}: {dockerfile} "
            "(Phase 6 has not yet written this project's Dockerfiles)"
        )

    tag = f"odyssey-bench-{profile}"
    build = _run_docker(["docker", "build", "-f", str(dockerfile), "-t", tag, str(_REPO_ROOT)])
    if build is None:
        return NotMeasured(f"docker build timed out for profile {profile!r}")
    if build.returncode != 0:
        return NotMeasured(f"docker build failed for profile {profile!r}: {_tail(build.stderr)}")

    inspect = _run_docker(["docker", "image", "inspect", "--format", "{{.Size}}", tag])
    if inspect is None:
        return NotMeasured(f"docker image inspect timed out for profile {profile!r}")
    if inspect.returncode != 0:
        return NotMeasured(
            f"docker image inspect failed for profile {profile!r}: {_tail(inspect.stderr)}"
        )

    try:
        size_bytes = int(inspect.stdout.strip())
    except ValueError:
        return NotMeasured(
            f"docker image inspect returned a non-numeric size for profile {profile!r}: "
            f"{inspect.stdout.strip()!r}"
        )
    return size_bytes / (1024 * 1024)


def _run_docker(cmd: list[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=_BUILD_TIMEOUT_S, check=False
        )
    except subprocess.TimeoutExpired:
        return None


def _tail(text: str, limit: int = _STDERR_TAIL_LIMIT) -> str:
    stripped = text.strip()
    return stripped[-limit:] if len(stripped) > limit else stripped

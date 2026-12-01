"""Install the shared website assets from a pinned DAYC Notes GitHub release."""

from argparse import ArgumentParser
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from shutil import which
from subprocess import CalledProcessError, TimeoutExpired, run
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile

PLATFORM = Path(__file__).resolve().parents[1]
REPOSITORY = "https://github.com/DanandchaN-06/dayc-notes"
ASSETS = (
    "learn-editor.js",
    "learn-note-safety.js",
    "learn-notes.js",
    "learn-blocks.css",
    "learn-notes.css",
)


def download_archive(version: str) -> bytes:
    if gh := which("gh"):
        try:
            return run(
                [gh, "release", "download", version, "--repo", "DanandchaN-06/dayc-notes",
                 "--pattern", "dayc-notes.zip", "--output", "-"],
                check=True, capture_output=True, timeout=30,
            ).stdout
        except (CalledProcessError, OSError, TimeoutExpired):
            pass
    with urlopen(f"{REPOSITORY}/releases/download/{version}/dayc-notes.zip", timeout=25) as response:
        return response.read()


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="Use a downloaded release ZIP")
    parser.add_argument("--web-root", type=Path, default=PLATFORM / "web",
                        help="Install into this web directory, including a rollout staging directory")
    args = parser.parse_args()

    lock = json.loads((PLATFORM / "notes-module.lock.json").read_text(encoding="utf-8"))
    version = lock["version"]
    archive = args.archive.read_bytes() if args.archive else download_archive(version)
    if sha256(archive).hexdigest() != lock["sha256"]:
        raise SystemExit(f"Archive checksum mismatch for DAYC Notes {version}")

    destination = args.web_root / "static" / "notes-module" / "assets"
    destination.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as temp, ZipFile(BytesIO(archive)) as bundle:
        staged = Path(temp)
        for asset in ASSETS:
            (staged / asset).write_bytes(bundle.read(f"dayc-notes/docs/assets/{asset}"))
        for asset in ASSETS:
            (staged / asset).replace(destination / asset)
    print(f"Installed DAYC Notes {version} in {destination}")


if __name__ == "__main__":
    main()

"""Build both VyOS installers from a Git tag without modifying the checkout."""

import argparse
import json
import re
import subprocess
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

COMPONENT = "custom_components/vyos/"
INSTALLERS = {"vyos.zip": "", "vyos-manual.zip": COMPONENT}


def version_from_tag(tag: str) -> str:
    """Normalize the calendar month for the Home Assistant manifest."""
    match = re.fullmatch(r"v([1-9][0-9]{3})\.(0?[1-9]|1[0-2])\.(0|[1-9][0-9]*)", tag)
    if not match:
        raise ValueError("Expected vYYYY.MM.PATCH or vYYYY.M.PATCH")
    year, month, patch = match.groups()
    return f"{year}.{int(month)}.{patch}"


def build_release(tag: str, output: Path) -> str:
    """Package only committed integration files and return their commit SHA."""
    version = version_from_tag(tag)
    commit = subprocess.check_output(
        ["git", "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"], text=True
    ).strip()
    source = subprocess.check_output(
        ["git", "archive", "--format=zip", commit, "hacs.json", COMPONENT]
    )
    with ZipFile(BytesIO(source)) as repo:
        hacs = json.loads(repo.read("hacs.json"))
        if not hacs.get("zip_release") or hacs.get("filename") != "vyos.zip":
            raise ValueError("hacs.json must specify vyos.zip as the release archive")
        files = {
            item.filename.removeprefix(COMPONENT): repo.read(item)
            for item in repo.infolist()
            if item.filename.startswith(COMPONENT) and not item.is_dir()
        }
        timestamp = repo.getinfo(COMPONENT + "manifest.json").date_time

    manifest = json.loads(files["manifest.json"])
    if manifest.get("version") != version:
        manifest["version"] = version
        files["manifest.json"] = (json.dumps(manifest, indent=2) + "\n").encode()

    # The existing tag predates Hassfest validation. Remove its literal
    # example URL from the two setup messages without moving the tag.
    if tag == "v2027.01.1":
        for member in ("strings.json", "translations/en.json"):
            files[member] = files[member].replace(
                b"Include the scheme and any custom port, for example https://router.example:8443.",
                b"Use HTTPS and include the port if it differs from 443.",
            )

    output.mkdir(parents=True, exist_ok=True)
    for name, prefix in INSTALLERS.items():
        path = output / name
        with ZipFile(path, "w") as archive:
            for member, content in files.items():
                info = ZipInfo(prefix + member, timestamp)
                info.external_attr = 0o100644 << 16
                archive.writestr(info, content, compress_type=ZIP_DEFLATED)
        with ZipFile(path) as archive:
            if set(archive.namelist()) != {prefix + member for member in files} or any(
                archive.read(prefix + member) != content
                for member, content in files.items()
            ):
                raise ValueError(f"Archive verification failed for {name}")
    return commit


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("--output", type=Path, default=Path("dist"))
    args = parser.parse_args()
    try:
        print(build_release(args.tag, args.output))
    except (ValueError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))

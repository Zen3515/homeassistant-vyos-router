"""Check calendar versions and both installer layouts against a tagged tree."""

import json
import subprocess
from pathlib import Path
from zipfile import ZipFile

import pytest

from tools.build_release import build_release, version_from_tag


@pytest.mark.parametrize(
    ("tag", "version"),
    [
        ("v2027.01.1", "2027.1.1"),
        ("v2027.1.0", "2027.1.0"),
        ("v2027.09.10", "2027.9.10"),
        ("v2027.12.123", "2027.12.123"),
    ],
)
def test_calendar_version(tag, version):
    assert version_from_tag(tag) == version


@pytest.mark.parametrize(
    "tag",
    [
        "2027.01.1",
        "v2027.00.1",
        "v2027.13.1",
        "v2027.01.01",
        "v2027.01.1-rc1",
        "v2027.01.1^",
        "main",
    ],
)
def test_invalid_tag(tag):
    with pytest.raises(ValueError, match="vYYYY"):
        version_from_tag(tag)


@pytest.mark.parametrize("tag", ["v2027.01.1", "v2028.11.2"])
def test_build_uses_tagged_files(tmp_path, monkeypatch, tag):
    """A manual backfill must not include newer or uncommitted source."""
    monkeypatch.chdir(tmp_path)
    component = Path("custom_components/vyos")
    (component / "translations").mkdir(parents=True)
    Path("hacs.json").write_text('{"filename":"vyos.zip","zip_release":true}')
    manifest = {"domain": "vyos", "version": "2026.12.3"}
    (component / "manifest.json").write_text(json.dumps(manifest))
    (component / "__init__.py").write_text("# tagged\n")
    old_help = "Include the scheme and any custom port, for example https://router.example:8443."
    for member in ("strings.json", "translations/en.json"):
        (component / member).write_text(json.dumps({"url": old_help}))
    subprocess.run(["git", "init", "-q"], check=True)
    subprocess.run(["git", "add", "custom_components", "hacs.json"], check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.com",
            "commit",
            "--no-gpg-sign",
            "-qm",
            "Tagged integration",
        ],
        check=True,
    )
    subprocess.run(["git", "tag", "--no-sign", tag], check=True)
    (component / "__init__.py").write_text("# local changes\n")
    (component / "temporary.pyc").write_bytes(b"cache")

    output = Path("dist")
    commit = build_release(tag, output)
    assert (
        commit
        == subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    )
    assert json.loads((component / "manifest.json").read_text()) == manifest
    assert (component / "__init__.py").read_text() == "# local changes\n"
    with (
        ZipFile(output / "vyos.zip") as hacs,
        ZipFile(output / "vyos-manual.zip") as manual,
    ):
        assert set(hacs.namelist()) == {
            "__init__.py",
            "manifest.json",
            "strings.json",
            "translations/en.json",
        }
        assert set(manual.namelist()) == {
            f"custom_components/vyos/{name}" for name in hacs.namelist()
        }
        for name in hacs.namelist():
            assert hacs.read(name) == manual.read(f"custom_components/vyos/{name}")
        assert hacs.read("__init__.py") == b"# tagged\n"
        assert json.loads(hacs.read("manifest.json")) == {
            **manifest,
            "version": version_from_tag(tag),
        }
        assert hacs.read("strings.json") == hacs.read("translations/en.json")
        assert (b"https://" in hacs.read("strings.json")) == (tag != "v2027.01.1")

"""PINNED_IMAGES_FILE: pinned images no running container reports."""
from pathlib import Path

from docker_release_feeds import load_pinned_images
from update_cache import _with_pinned


def test_loads_pinned_images_but_not_floats(tmp_path: Path):
    path = tmp_path / "versions.yaml"
    path.write_text(
        "images:\n"
        "  anchore/syft:\n    tag: v1.57.2\n    digest: sha256:abc\n    policy: approve\n"
        "  ghcr.io/me/app:\n    tag: main\n    policy: float\n"
        "  postgres:\n    tag: '17.10'\n"
    )
    assert load_pinned_images(path) == ["anchore/syft:v1.57.2", "postgres:17.10"]


def test_missing_or_broken_file(tmp_path: Path):
    assert load_pinned_images(None) == []
    assert load_pinned_images(tmp_path / "nope.yaml") == []
    (tmp_path / "bad.yaml").write_text("images: [unclosed")
    assert load_pinned_images(tmp_path / "bad.yaml") == []


def test_running_images_win_over_pinned_ones():
    images, extra = _with_pinned(
        ["redis:8.2@sha256:abc", "anchore/grype:v0.122.1"],
        ["redis:8.2", "anchore/grype:v0.122.1", "anchore/syft:v1.57.2"],
    )
    assert images == ["redis:8.2@sha256:abc", "anchore/grype:v0.122.1", "anchore/syft:v1.57.2"]
    assert extra == {"anchore/syft:v1.57.2"}

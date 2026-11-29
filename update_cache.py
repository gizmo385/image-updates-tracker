import asyncio
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import docker
import httpx
from opentelemetry import trace

from docker_release_feeds import (
    get_running_images,
    load_ignored,
    load_names,
    load_overrides,
    load_pinned_images,
    load_release_exclusions,
    resolve_image,
    strip_tag,
)
import image_tags
from github_releases import Release, get_releases_since
from registry import resolve_version_from_registry

# Refreshes run from timers and background threads, so they get their own root
# span for the Docker/GitHub/registry calls to hang off.
tracer = trace.get_tracer("image-updates-tracker")
from version import _tag_from_image, _version_from_env, get_current_version

logger = logging.getLogger(__name__)

# A pin-tool versions.yaml whose pinned images are checked too, even when no
# running container reports them (e.g. a Dockerfile's base images).
PINNED_IMAGES_FILE = os.environ.get("PINNED_IMAGES_FILE")


def _with_pinned(running: list[str], pinned: list[str]) -> tuple[list[str], set[str]]:
    """Running images, then each pinned one no running container already uses.

    Returns the list and the pinned images it added: those are often not in
    the local image store (BuildKit keeps a build's base images to itself), so
    their version falls back to the pinned tag.
    """
    have = {strip_tag(i) for i in running}
    extra = [i for i in pinned if strip_tag(i) not in have]
    return running + extra, set(extra)

REFRESH_INTERVAL = 30 * 60  # Every 30 minutes


@dataclass
class ServiceStatus:
    name: str
    owner: str
    repo: str
    current_version: str
    releases: list[Release]
    image: str = ""
    version_source: str = ""
    # Newer releases whose image isn't in the registry yet (see image_tags.py).
    # ``releases`` holds only what can be pulled when image_verified is set.
    waiting: list[Release] = field(default_factory=list)
    # The image tag found in the registry for the newest of ``releases``.
    latest_tag: str = ""
    image_verified: bool = False

    @property
    def has_updates(self) -> bool:
        return bool(self.releases)

    @property
    def latest_version(self) -> str:
        return self.releases[0].tag if self.releases else self.current_version

    @property
    def html_url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}/releases"

    @property
    def image_url(self) -> str | None:
        """URL to the image on its container registry, or None if unknown."""
        if not self.image:
            return None
        stripped = strip_tag(self.image)
        # GHCR
        if stripped.startswith("ghcr.io/"):
            parts = stripped.removeprefix("ghcr.io/").split("/")
            if len(parts) >= 2:
                return f"https://github.com/{parts[0]}/{parts[1]}/pkgs/container/{parts[1]}"
            return None
        # Skip non-Docker Hub registries (hostname-like first segment)
        first_seg = stripped.split("/")[0]
        if "." in first_seg or ":" in first_seg:
            return None
        # Docker Hub official images (no namespace)
        if "/" not in stripped:
            return f"https://hub.docker.com/_/{stripped}"
        # Docker Hub user images
        parts = stripped.split("/")
        if len(parts) == 2:
            return f"https://hub.docker.com/r/{parts[0]}/{parts[1]}"
        return None


_lock = threading.Lock()
_services: dict[str, ServiceStatus] = {}
_last_updated: float = 0.0
_refresh_lock = threading.Lock()
_refreshing = False


def get() -> tuple[dict[str, ServiceStatus], float]:
    with _lock:
        return dict(_services), _last_updated


def is_refreshing() -> bool:
    return _refreshing


def _set(services: dict[str, ServiceStatus]) -> None:
    global _services, _last_updated
    with _lock:
        _services = services
        _last_updated = time.time()


def _is_local(image: str, docker_client: docker.DockerClient) -> bool:
    try:
        docker_client.images.get(image)
        return True
    except Exception:
        return False


async def fetch(
    overrides_path: Path,
    images: list[str] | None = None,
) -> dict[str, ServiceStatus]:
    """Fetch update status for all services.

    If *images* is given, check those specific image references instead of
    discovering images from running Docker containers.
    """
    overrides = load_overrides(overrides_path)
    names = load_names(overrides_path)
    ignored = load_ignored(overrides_path)
    exclusions = load_release_exclusions(overrides_path)
    docker_client = docker.from_env()
    pinned_only: set[str] = set()
    if images is None:
        images, pinned_only = _with_pinned(
            get_running_images(docker_client=docker_client),
            load_pinned_images(Path(PINNED_IMAGES_FILE) if PINNED_IMAGES_FILE else None),
        )

    async with httpx.AsyncClient() as client:
        # Resolve images to repos, deduplicated by repo name.
        # For images whose tag isn't a version (e.g. redis:alpine), fall back to
        # a Docker Hub digest lookup to find the actual running version.
        # owner/repo -> (owner, repo, version, image, version_source)
        seen: dict[str, tuple[str, str, str, str, str]] = {}
        for image in images:
            repo_str = resolve_image(image, overrides, docker_client=docker_client)
            if not repo_str:
                continue
            if repo_str in ignored:
                logger.debug("Skipping ignored repo %s", repo_str)
                continue
            if repo_str in seen:
                continue
            owner, repo = repo_str.split("/", 1)
            try:
                version = await resolve_version_from_registry(
                    image, client, docker_client=docker_client
                )
            except Exception:
                logger.warning("Registry version lookup failed for %s; falling back", image, exc_info=True)
                version = None
            if version:
                version_source = "Docker Hub digest"
            elif image in pinned_only and not _is_local(image, docker_client):
                version = _tag_from_image(image)
                if not version:
                    continue
                version_source = "Pinned tag"
            else:
                version = get_current_version(image, docker_client=docker_client)
                if not version:
                    continue
                # Determine which source was used
                try:
                    img = docker_client.images.get(image)
                    oci_version = (img.labels or {}).get(
                        "org.opencontainers.image.version"
                    )
                except Exception:
                    oci_version = None
                if oci_version:
                    version_source = "OCI label"
                elif _version_from_env(image, docker_client=docker_client):
                    version_source = "Environment Variable"
                else:
                    version_source = "Image Tag"
            seen[repo_str] = (owner, repo, version, image, version_source)

        items = list(seen.values())
        releases_results = await asyncio.gather(
            *[
                get_releases_since(
                    client, owner, repo, version,
                    excluded_words=exclusions.for_repo(owner, repo),
                )
                for owner, repo, version, _image, _vs in items
            ],
            return_exceptions=True,
        )
        releases_list: list[list[Release]] = []
        for (owner, repo, _v, _i, _vs), result in zip(items, releases_results):
            if isinstance(result, BaseException):
                logger.warning("Releases lookup failed for %s/%s: %s", owner, repo, result)
                releases_list.append([])
            else:
                releases_list.append(result)

        # Only offer a release once its image is in the registry.
        registry = image_tags.Registry(client)
        checks = await asyncio.gather(
            *[
                image_tags.check(registry, image, version, releases)
                for (_o, _r, version, image, _vs), releases in zip(items, releases_list)
            ],
            return_exceptions=True,
        )
        for (owner, repo, _v, _i, _vs), result in zip(items, checks):
            if isinstance(result, BaseException):
                logger.warning("Image tag check failed for %s/%s: %r", owner, repo, result)
        checks = [None if isinstance(c, BaseException) else c for c in checks]

    def _display_name(owner: str, repo: str) -> str:
        key = f"{owner}/{repo}"
        if key in names:
            return names[key]
        return repo.replace("-", " ").replace("_", " ").title()

    return {
        _display_name(owner, repo): ServiceStatus(
            name=_display_name(owner, repo),
            owner=owner,
            repo=repo,
            current_version=version,
            releases=releases if checked is None else checked.available,
            image=image,
            version_source=version_source,
            waiting=[] if checked is None else checked.waiting,
            latest_tag="" if checked is None else checked.latest_tag,
            image_verified=checked is not None,
        )
        for (owner, repo, version, image, version_source), releases, checked in zip(
            items, releases_list, checks
        )
    }


async def refresh_async(overrides_path: Path) -> None:
    """Refresh the cache."""
    with tracer.start_as_current_span("refresh update cache") as span:
        try:
            services = await fetch(overrides_path)
            _set(services)
            span.set_attribute("services.checked", len(services))
            logger.info("Cache refreshed: %d services checked", len(services))
        except Exception as exc:
            span.record_exception(exc)
            span.set_status(trace.StatusCode.ERROR)
            logger.exception("Failed to refresh update cache")


def refresh(overrides_path: Path) -> None:
    """Refresh the cache (sync — for use in Flask background thread).

    Serialized via _refresh_lock so manual and periodic refreshes can't overlap.
    """
    global _refreshing
    with _refresh_lock:
        _refreshing = True
        try:
            asyncio.run(refresh_async(overrides_path))
        finally:
            _refreshing = False


def trigger_refresh(overrides_path: Path) -> bool:
    """Kick off a refresh in a background thread. Returns False if one is already running."""
    if _refreshing:
        return False
    threading.Thread(
        target=refresh, args=(overrides_path,), daemon=True, name="cache-refresh-manual"
    ).start()
    return True


def start_background_refresh(
    interval: int = REFRESH_INTERVAL,
    overrides_path: Path = Path("overrides.yaml"),
) -> None:
    """Start a daemon thread that refreshes the cache periodically."""

    def _loop() -> None:
        refresh(overrides_path)
        while True:
            time.sleep(interval)
            refresh(overrides_path)

    threading.Thread(target=_loop, daemon=True, name="cache-refresh").start()

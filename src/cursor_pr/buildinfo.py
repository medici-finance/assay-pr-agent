"""Build record that ci/publish-image.sh bakes into the container image."""
from dataclasses import dataclass
import json
import re
from pathlib import Path

BUILD_INFO = Path("/opt/reviewer/build-info.json")


@dataclass(frozen=True)
class Build:
    sha: str
    tags: tuple[str, ...]
    built_at: str


def load(path=BUILD_INFO):
    """Read the image's build record, or return None outside a built image."""
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    sha = str(record.get("sha") or "").strip()
    tags = tuple(str(record.get("tags") or "").split())
    built_at = str(record.get("built_at") or "").strip()
    if not (sha or tags or built_at):
        return None
    return Build(sha, tags, built_at)


def banner(build=None):
    """One line naming the commit, published tags and build time of the running image."""
    build = build or load()
    if build is None:
        return "Assay PR Agent build: unknown (no build record in this image)"
    parts = []
    if build.sha:
        parts.append("commit " + build.sha)
    if build.tags:
        parts.append("tags " + ", ".join(build.tags))
    if build.built_at:
        parts.append("built " + build.built_at)
    return "Assay PR Agent build: " + (", ".join(parts) if parts else "unknown")


# A release tag as ci/publish-image.sh publishes it: vX.Y.Z with an optional pre-release suffix.
RELEASE = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]{1,40})?")
SHA = re.compile(r"[0-9a-f]{7,64}")
# Outside a published image no record names the build. pyproject's version is not bumped on release,
# so it is not quoted: a local run says only that it is a development build.
LOCAL = "dev"


def version(build=None):
    """The agent version a posted review names: the release tag of a tag build, main@<short commit> of a
    main build, sha-<short commit> of another published build, dev@<short commit> for an image built locally
    with a commit but no published tag, and `dev` for a local run or a local image without one."""
    build = build or load()
    if build is None:
        return LOCAL
    release = next((tag for tag in build.tags if RELEASE.fullmatch(tag)), None)
    if release:
        return release
    commit = build.sha if SHA.fullmatch(build.sha) else ""
    if "main" in build.tags and commit:
        return "main@" + commit[:7]
    if commit and any(tag.startswith("git-ref-") for tag in build.tags):
        # The only other tag ci/publish-image.sh publishes: a git tag the registry grammar cannot take.
        return "sha-" + commit[:7]
    # No published tag: a local build, even one given a commit.
    return LOCAL + "@" + commit[:7] if commit else LOCAL

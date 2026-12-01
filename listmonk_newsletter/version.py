"Version handling for listmonk-newsletter"

import importlib.metadata
from pathlib import Path

PACKAGE_NAME = "listmonk-newsletter"
FALLBACK_VERSION = "0.1.0"


def is_local_source_checkout() -> bool:
    "Check if the code is running from a local source checkout"

    package_dir = Path(__file__).resolve().parent
    # flat layout (module-root = "") places repo root one level above the package directory
    repo_root = package_dir.parent

    return (repo_root / ".git").exists() and (repo_root / "pyproject.toml").exists()


def get_version() -> str:
    "Get the version string, appending .dev if running from source"

    try:
        version = importlib.metadata.version(PACKAGE_NAME)
    except importlib.metadata.PackageNotFoundError:
        version = FALLBACK_VERSION

    if not is_local_source_checkout():
        return version

    if version.endswith(".dev"):
        return version

    return f"{version}.dev"


__version__ = get_version()

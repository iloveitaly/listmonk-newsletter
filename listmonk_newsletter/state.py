from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import BaseModel, Field

ROOT_DIR = Path(__file__).parent.parent.resolve()
DATA_DIR = ROOT_DIR / "data"
STATE_PATH = DATA_DIR / "state.json"

LEGACY_FEED_LINKS_FILENAME = "processed_links.txt"
LEGACY_GITHUB_CHECKED_FILENAME = "last_github_checked.txt"
LEGACY_READWISE_CHECKED_FILENAME = "last_readwise_checked.txt"


class NewsletterState(BaseModel):
    processed_links: list[str] = Field(default_factory=list)
    last_github_checked: str | None = None
    github_repo_checkpoints: dict[str, str] = Field(default_factory=dict)
    last_readwise_checked: str | None = None


def _read_optional_text(path: Path) -> str | None:
    if not path.exists():
        return None

    content = path.read_text(encoding="utf-8").strip()
    return content or None


def _load_legacy_state(data_dir: Path) -> NewsletterState:
    links_text = _read_optional_text(data_dir / LEGACY_FEED_LINKS_FILENAME)
    processed_links = links_text.splitlines() if links_text is not None else []

    return NewsletterState(
        processed_links=processed_links,
        last_github_checked=_read_optional_text(
            data_dir / LEGACY_GITHUB_CHECKED_FILENAME
        ),
        last_readwise_checked=_read_optional_text(
            data_dir / LEGACY_READWISE_CHECKED_FILENAME
        ),
    )


def load_state(state_path: Path = STATE_PATH) -> NewsletterState:
    """
    Load persisted newsletter state from JSON, falling back to legacy text files.
    """

    if state_path.exists():
        content = state_path.read_text(encoding="utf-8").strip()
        if not content:
            return NewsletterState()

        return NewsletterState.model_validate_json(content)

    return _load_legacy_state(state_path.parent)


def save_state(state: NewsletterState, state_path: Path = STATE_PATH) -> None:
    """
    Write newsletter state atomically using a temporary file in the target directory.
    """

    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = state.model_dump_json(indent=2) + "\n"

    # write in the same directory so Path.replace is an atomic rename on POSIX filesystems
    with NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=state_path.parent,
        prefix=f".{state_path.name}.",
        suffix=".tmp",
        delete=False,
    ) as tmp_file:
        tmp_file.write(payload)
        tmp_path = Path(tmp_file.name)

    tmp_path.replace(state_path)

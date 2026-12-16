from pathlib import Path
from tempfile import NamedTemporaryFile

from decouple import config
from pydantic import BaseModel, Field

ROOT_DIR = Path(__file__).parent.parent.resolve()
STATE_FILENAME = "state.json"


def resolve_data_dir() -> Path:
    """
    Resolve runtime data directory from DATA_DIR env var, cwd/data, or package root fallback.
    """

    configured = config("DATA_DIR", default=None)
    if configured is not None and configured:
        return Path(configured).expanduser().resolve()

    cwd_data_dir = Path.cwd() / "data"
    if cwd_data_dir.is_dir():
        return cwd_data_dir.resolve()

    return ROOT_DIR / "data"


def resolve_state_path() -> Path:
    return resolve_data_dir() / STATE_FILENAME


DATA_DIR = resolve_data_dir()
STATE_PATH = resolve_state_path()


class NewsletterState(BaseModel):
    processed_links: list[str] = Field(default_factory=list)
    last_github_checked: str | None = None
    github_repo_checkpoints: dict[str, str] = Field(default_factory=dict)
    last_readwise_checked: str | None = None


def load_state(state_path: Path | None = None) -> NewsletterState:
    "Load persisted newsletter state from JSON"

    target_path = state_path or resolve_state_path()
    if not target_path.exists():
        return NewsletterState()

    content = target_path.read_text(encoding="utf-8").strip()
    if not content:
        return NewsletterState()

    return NewsletterState.model_validate_json(content)


def save_state(state: NewsletterState, state_path: Path | None = None) -> None:
    """
    Write newsletter state atomically using a temporary file in the target directory.
    """

    target_path = state_path or resolve_state_path()
    target_path.parent.mkdir(parents=True, exist_ok=True)
    payload = state.model_dump_json(indent=2) + "\n"

    # write in the same directory so Path.replace is an atomic rename on POSIX filesystems
    with NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=target_path.parent,
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        delete=False,
    ) as tmp_file:
        tmp_file.write(payload)
        tmp_path = Path(tmp_file.name)

    tmp_path.replace(target_path)

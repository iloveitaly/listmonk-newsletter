"""
Fetches articles read in Readwise Reader with specific tags.
Used in generate_campaign() to build the optional reading list section.
"""

from pprint import pprint

import click
import funcy as f
import httpx
from decouple import config
from pydantic import BaseModel, Field
from structlog_config import configure_logger
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential
from whenever import SYSTEM_TZ, Instant, ZonedDateTime

from .state import load_state, save_state

log = configure_logger()

READWISE_LIST_URL = "https://readwise.io/api/v3/list/"
HTTP_TIMEOUT_SECONDS = 30.0
MAX_RETRY_ATTEMPTS = 3
DEFAULT_LOOKBACK_DAYS = 30


class ReadwiseTagPayload(BaseModel):
    created: int
    name: str | None = None
    type: str | None = None


class ReadwiseDocumentPayload(BaseModel):
    id: str
    url: str
    source_url: str | None = None
    title: str
    author: str | None = None
    word_count: int | None = None
    reading_progress: float
    updated_at: str
    notes: str | None = None
    summary: str | None = None
    tags: dict[str, ReadwiseTagPayload] = Field(default_factory=dict)


class ReadwiseListResponse(BaseModel):
    results: list[ReadwiseDocumentPayload] = Field(default_factory=list)
    nextPageCursor: str | None = None


class ReadwiseArticle(BaseModel):
    id: str
    url: str | None = None
    title: str
    author: str | None = None
    word_count: int | None = None
    reading_progress: float
    updated_at: str
    tagged_at: str | None = None
    notes: str | None = None
    summary: str | None = None


def resolve_public_article_url(doc: ReadwiseDocumentPayload) -> str | None:
    """
    Return a publicly linkable HTTP(S) URL for a Readwise document, or None for
    forwarded emails (`mailto:reader-forwarded-email/...`) and private Readwise links.
    """

    for candidate in (doc.source_url, doc.url):
        if candidate is None:
            continue
        cleaned = candidate.strip()
        if not cleaned.startswith(("http://", "https://")):
            continue
        if cleaned.startswith(
            ("https://read.readwise.io/", "http://read.readwise.io/")
        ):
            continue
        return cleaned

    return None


def should_retry_readwise_error(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True

    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500 or exc.response.status_code == 429

    return False


def get_last_readwise_check() -> ZonedDateTime | None:
    stored = load_state().last_readwise_checked
    if stored is None or not stored:
        return None

    return Instant.parse_iso(stored).to_tz(SYSTEM_TZ)


def update_last_readwise_check(timestamp: ZonedDateTime) -> None:
    state = load_state()
    state.last_readwise_checked = timestamp.format_iso()
    save_state(state)


@retry(
    wait=wait_exponential(),
    stop=stop_after_attempt(MAX_RETRY_ATTEMPTS),
    retry=retry_if_exception(should_retry_readwise_error),
)
def fetch_readwise_page(
    token: str, tag: str, since: ZonedDateTime, page_cursor: str | None
) -> ReadwiseListResponse:
    params = f.compact(
        {
            "tag": tag,
            # readwise rejects IANA bracketed timezone suffixes emitted by ZonedDateTime.format_iso()
            "updatedAfter": since.format_iso().split("[")[0],
            "pageCursor": page_cursor,
        }
    )
    # funcy.compact returns a union of collection types in pyright without stubs
    assert isinstance(params, dict)

    log.info(
        "fetching readwise articles",
        tag=tag,
        since=since.format_iso(),
        page_cursor=page_cursor,
    )

    response = httpx.get(
        READWISE_LIST_URL,
        headers={"Authorization": f"Token {token}"},
        params=params,
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    response.raise_for_status()

    return ReadwiseListResponse.model_validate_json(response.content)


def parse_readwise_article(
    doc: ReadwiseDocumentPayload, tag: str, since: ZonedDateTime
) -> ReadwiseArticle | None:
    """
    Convert a Readwise document into a ReadwiseArticle if the target tag was applied after since.
    """

    if tag not in doc.tags:
        log.info("skipping article: tag not found", article_id=doc.id, title=doc.title)
        return None

    tag_created = Instant.from_timestamp(
        doc.tags[tag].created, unit="millisecond"
    ).to_tz(SYSTEM_TZ)
    # exclude exact boundary matches so watermarked articles are not re-included
    if tag_created <= since:
        log.info(
            "skipping article: tag created before cutoff",
            article_id=doc.id,
            title=doc.title,
            tag_created=tag_created.format_iso(),
            cutoff=since.format_iso(),
        )
        return None

    if doc.notes is None or not doc.notes:
        log.warning(
            "article missing notes, using summary instead",
            article_id=doc.id,
            title=doc.title,
        )

    return ReadwiseArticle(
        id=doc.id,
        url=resolve_public_article_url(doc),
        title=doc.title,
        author=doc.author,
        word_count=doc.word_count,
        reading_progress=doc.reading_progress,
        updated_at=doc.updated_at,
        tagged_at=tag_created.format_iso(),
        notes=doc.notes,
        summary=doc.summary,
    )


def _article_timestamp(article: ReadwiseArticle) -> Instant:
    return Instant.parse_iso(article.tagged_at or article.updated_at)


def limit_readwise_articles(
    articles: list[ReadwiseArticle],
    max_links: int,
) -> tuple[list[ReadwiseArticle], ZonedDateTime | None]:
    """
    Return up to max_links articles in oldest-first order and a watermark when truncated.
    """

    assert max_links > 0

    sorted_articles = sorted(
        articles,
        key=lambda article: (_article_timestamp(article), article.id),
    )
    if len(sorted_articles) <= max_links:
        return sorted_articles, None

    selected = sorted_articles[:max_links]
    watermark = _article_timestamp(selected[-1]).to_tz(SYSTEM_TZ)

    log.info(
        "readwise articles limited",
        total=len(sorted_articles),
        included=len(selected),
        max_links=max_links,
        watermark=watermark.format_iso(),
    )
    return selected, watermark


def get_readwise_articles(
    token: str,
    tag: str,
    since: ZonedDateTime | None = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
) -> list[ReadwiseArticle]:
    """
    Fetch all Readwise Reader articles tagged with tag after since across paginated responses.
    """

    cutoff = since or Instant.now().to_tz(SYSTEM_TZ).add(days=-lookback_days)
    articles: list[ReadwiseArticle] = []
    page_cursor: str | None = None

    while True:
        page = fetch_readwise_page(token, tag, cutoff, page_cursor)

        for doc in page.results:
            article = parse_readwise_article(doc, tag, cutoff)
            if article is None:
                continue

            articles.append(article)

        page_cursor = page.nextPageCursor
        if page_cursor is None or not page_cursor:
            break

    articles.sort(key=lambda article: (_article_timestamp(article), article.id))
    log.info("fetched readwise articles", count=len(articles))
    return articles


@click.command()
@click.option("--token", help="Readwise API token (or set READWISE_API_TOKEN env var)")
@click.option("--tag", help="Tag to filter articles (or set READWISE_TAG env var)")
@click.option(
    "--summary-days",
    type=int,
    default=DEFAULT_LOOKBACK_DAYS,
    help="Days to look back (default: 30)",
)
def cli(token: str | None, tag: str | None, summary_days: int) -> None:
    "Test Readwise Reader integration by fetching articles with a specific tag"

    readwise_token = token or config("READWISE_API_TOKEN", default=None)
    readwise_tag = tag or config("READWISE_TAG", default=None)

    if readwise_token is None or not readwise_token:
        click.echo(
            "Error: READWISE_API_TOKEN not set. Either pass --token or set environment variable.",
            err=True,
        )
        return

    if readwise_tag is None or not readwise_tag:
        click.echo(
            "Error: READWISE_TAG not set. Either pass --tag or set environment variable.",
            err=True,
        )
        return

    click.echo(
        f"Fetching articles with tag '{readwise_tag}' (lookback: {summary_days} days)..."
    )

    last_checked = get_last_readwise_check()
    if last_checked:
        click.echo(f"Last checked: {last_checked.format_iso()}")
    else:
        click.echo("No previous check found - using lookback period")

    articles = get_readwise_articles(
        token=readwise_token,
        tag=readwise_tag,
        since=last_checked,
        lookback_days=summary_days,
    )

    click.echo(f"\nFound {len(articles)} articles:\n")
    pprint([article.model_dump() for article in articles])


if __name__ == "__main__":
    cli()

from datetime import UTC
from pathlib import Path

import click
import css_inline
import dateparser
import feedparser
import funcy as f
import funcy_pipe as fp
import html2text
import httpx
import jinja2
from decouple import Csv, config
from lxml import etree
from lxml import html as lxml_html
from markdown import markdown
from pydantic import BaseModel, ConfigDict, Field
from structlog_config import configure_logger
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential
from whenever import SYSTEM_TZ, Instant, ZonedDateTime

from .readwise import (
    ReadwiseArticle,
    get_readwise_articles,
    limit_readwise_articles,
)
from .state import (
    DATA_DIR,
    NewsletterState,
    load_state,
    resolve_data_dir,
    save_state,
)
from .subject_generation import build_subject_entry, generate_subject_line
from .summarize_github import (
    fetch_github_activity,
    generate_summary_prompt,
    limit_github_activity,
    summarize_with_gemini,
)
from .version import __version__

__all__ = ["__version__", "cli", "generate_campaign"]

log = configure_logger()

CONTENT_TEMPLATE_FILENAME = "template.j2"
CONTENT_TEMPLATE_PATH = DATA_DIR / CONTENT_TEMPLATE_FILENAME
DEFAULT_PREVIEW_PATH = Path("tmp") / "preview.html"

HTTP_TIMEOUT_SECONDS = 30.0
MAX_RETRY_ATTEMPTS = 8
FIRST_RUN_ENTRY_LIMIT = 5
DEFAULT_SUMMARY_DAYS = 30
DEFAULT_READWISE_MAX_LINKS = 5
DEFAULT_GITHUB_MAX_LINKS = 8
DEFAULT_LISTMONK_LIST_IDS = "1"
DEFAULT_LISTMONK_MESSENGER = "email"
TRACK_LINK_SUFFIX = "@TrackLink"


class GitHubSummaryResult(BaseModel):
    html: str | None = None
    checkpoint: str | None = None
    repo_checkpoints: dict[str, str] | None = None
    included_count: int = 0
    total_count: int = 0

    @property
    def remaining_count(self) -> int:
        return self.total_count - self.included_count


class ReadwiseDigestResult(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    articles: list[ReadwiseArticle] = Field(default_factory=list)
    checkpoint: ZonedDateTime | None = None
    total_count: int = 0

    @property
    def included_count(self) -> int:
        return len(self.articles)

    @property
    def remaining_count(self) -> int:
        return self.total_count - self.included_count


def get_listmonk_url() -> str:
    return config("LISTMONK_URL", cast=str)


def get_listmonk_list_ids() -> list[int]:
    list_ids = config(
        "LISTMONK_LIST_IDS", cast=Csv(int), default=DEFAULT_LISTMONK_LIST_IDS
    )
    assert isinstance(list_ids, list)
    return list_ids


def get_listmonk_messenger() -> str:
    return config("LISTMONK_MESSENGER", cast=str, default=DEFAULT_LISTMONK_MESSENGER)


def get_listmonk_request_headers() -> dict[str, str]:
    username = config("LISTMONK_USERNAME", cast=str)
    api_token = config("LISTMONK_API_TOKEN", cast=str)

    return {
        "Content-Type": "application/json;charset=utf-8",
        "Authorization": f"token {username}:{api_token}",
    }


def should_retry_http_error(exc: BaseException) -> bool:
    """
    Retry only transient transport errors, rate limits (429), and 5xx server failures.
    """

    if isinstance(exc, httpx.TransportError):
        return True

    if not isinstance(exc, httpx.HTTPStatusError):
        return False

    status_code = exc.response.status_code
    if status_code in (401, 403):
        log.error("listmonk authentication failed", status_code=status_code)
        return False

    return status_code >= 500 or status_code == 429


def parse_send_at_utc(send_at_text: str) -> str:
    """
    Parse a human-readable future schedule expression in local time and format as UTC ISO-8601.
    """

    parsed_date = dateparser.parse(
        send_at_text,
        settings={
            "PREFER_DATES_FROM": "future",
            "RETURN_AS_TIMEZONE_AWARE": True,
        },
    )
    if parsed_date is None:
        raise ValueError("LISTMONK_SEND_AT could not be parsed")

    return parsed_date.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def append_track_link_to_html(html: str) -> str:
    """
    Append Listmonk's @TrackLink suffix to http(s) anchor hrefs in rendered HTML fragments.
    """

    if not html.strip():
        return html

    wrapper = lxml_html.fromstring(f"<div>{html}</div>")
    for anchor in wrapper.iter("a"):
        href = anchor.get("href", "")
        if not href.startswith(("http://", "https://")):
            continue

        if href.endswith(TRACK_LINK_SUFFIX):
            continue

        anchor.set("href", f"{href}{TRACK_LINK_SUFFIX}")

    rendered = lxml_html.tostring(wrapper, encoding="unicode")
    assert isinstance(rendered, str)
    # strip the synthetic <div>...</div> wrapper added for fragment parsing
    return str(rendered).removeprefix("<div>").removesuffix("</div>")


def read_last_github_checked(state: NewsletterState, default_days: int) -> str:
    if state.last_github_checked is not None and state.last_github_checked:
        return state.last_github_checked

    log.info("github last checked missing", default_days=default_days)
    return Instant.now().to_tz(SYSTEM_TZ).add(days=-default_days).format_iso()


def build_github_summary_html(
    state: NewsletterState,
) -> GitHubSummaryResult:
    github_token = config("GITHUB_TOKEN", default=None)
    google_api_key = config("GOOGLE_API_KEY", default=None)

    if (
        github_token is None
        or not github_token
        or google_api_key is None
        or not google_api_key
    ):
        log.info(
            "github summary skipped",
            github_token_present=github_token is not None,
            google_api_key_present=google_api_key is not None,
        )
        return GitHubSummaryResult()

    username = config("GITHUB_USERNAME")
    days = config("GITHUB_SUMMARY_DAYS", cast=int, default=DEFAULT_SUMMARY_DAYS)
    max_links = config("GITHUB_MAX_LINKS", cast=int, default=DEFAULT_GITHUB_MAX_LINKS)

    log.info(
        "generating github summary",
        username=username,
        days=days,
        max_links=max_links,
    )

    last_checked = read_last_github_checked(state, days)
    activity = fetch_github_activity(
        username, last_checked, state.github_repo_checkpoints
    )
    now_checkpoint = Instant.now().to_tz(SYSTEM_TZ).format_iso()

    if not activity.releases and not activity.new_repos:
        log.info("github summary skipped", reason="no_activity")
        return GitHubSummaryResult(checkpoint=now_checkpoint, repo_checkpoints={})

    limited = limit_github_activity(activity, max_links)
    if limited.truncated:
        next_checkpoint = last_checked
        next_repo_checkpoints = {
            **state.github_repo_checkpoints,
            **limited.included_repo_checkpoints,
        }
    else:
        next_checkpoint = now_checkpoint
        next_repo_checkpoints = {}

    prompt = generate_summary_prompt(limited.activity, username)
    summary_markdown = summarize_with_gemini(prompt)
    summary_html = append_track_link_to_html(markdown(summary_markdown))

    log.info("github summary generated")
    return GitHubSummaryResult(
        html=summary_html,
        checkpoint=next_checkpoint,
        repo_checkpoints=next_repo_checkpoints,
        included_count=limited.included_repos,
        total_count=limited.total_repos,
    )


def build_readwise_articles(
    state: NewsletterState,
) -> ReadwiseDigestResult:
    readwise_token = config("READWISE_API_TOKEN", default=None)
    readwise_tag = config("READWISE_TAG", default=None)

    if (
        readwise_token is None
        or not readwise_token
        or readwise_tag is None
        or not readwise_tag
    ):
        log.error(
            "no token or tag, readwise articles skipped",
            readwise_token_present=readwise_token is not None,
            readwise_tag_present=readwise_tag is not None,
        )
        return ReadwiseDigestResult()

    summary_days = config(
        "READWISE_SUMMARY_DAYS", cast=int, default=DEFAULT_SUMMARY_DAYS
    )
    max_links = config(
        "READWISE_MAX_LINKS", cast=int, default=DEFAULT_READWISE_MAX_LINKS
    )
    log.info(
        "fetching readwise articles",
        tag=readwise_tag,
        summary_days=summary_days,
        max_links=max_links,
    )

    last_checked = (
        Instant.parse_iso(state.last_readwise_checked).to_tz(SYSTEM_TZ)
        if state.last_readwise_checked is not None and state.last_readwise_checked
        else None
    )

    articles = get_readwise_articles(
        token=readwise_token,
        tag=readwise_tag,
        since=last_checked,
        lookback_days=summary_days,
    )
    now_checkpoint = Instant.now().to_tz(SYSTEM_TZ)

    if not articles:
        log.info("readwise articles empty, advancing checkpoint")
        return ReadwiseDigestResult(checkpoint=now_checkpoint)

    selected_articles, watermark = limit_readwise_articles(articles, max_links)
    next_checkpoint = watermark if watermark is not None else now_checkpoint

    log.info(
        "readwise articles fetched",
        total=len(articles),
        included=len(selected_articles),
    )
    return ReadwiseDigestResult(
        articles=selected_articles,
        checkpoint=next_checkpoint,
        total_count=len(articles),
    )


def merge_processed_links(
    existing_links: list[str], new_entries: list[feedparser.FeedParserDict]
) -> list[str]:
    return list(
        f.distinct([*existing_links, *(str(entry.link) for entry in new_entries)])
    )


@retry(
    wait=wait_exponential(),
    stop=stop_after_attempt(MAX_RETRY_ATTEMPTS),
    retry=retry_if_exception(should_retry_http_error),
)
def get_og_image(url: str) -> str | None:
    "Pull the og:image URL tied to a blog post"

    response = httpx.get(url, follow_redirects=True, timeout=HTTP_TIMEOUT_SECONDS)
    response.raise_for_status()

    tree = etree.fromstring(response.content, etree.HTMLParser())
    og_image = tree.find("head/meta[@property='og:image']")

    if og_image is None:
        return None

    content = og_image.get("content")
    assert content is None or isinstance(content, str)
    return content


def attach_og_image(entry: feedparser.FeedParserDict) -> feedparser.FeedParserDict:
    "Return a shallow copy of a feed entry with its og:image URL attached"

    entry_copy = feedparser.FeedParserDict(entry)
    entry_copy["image"] = get_og_image(str(entry.link))
    return entry_copy


@retry(
    wait=wait_exponential(),
    stop=stop_after_attempt(MAX_RETRY_ATTEMPTS),
    retry=retry_if_exception(should_retry_http_error),
)
def create_campaign(title: str, body: str) -> int:
    listmonk_send_at = config("LISTMONK_SEND_AT", cast=str, default=None)
    listmonk_template = config("LISTMONK_TEMPLATE", cast=int, default=None)
    send_at = (
        parse_send_at_utc(listmonk_send_at)
        if listmonk_send_at is not None and listmonk_send_at
        else None
    )

    # https://listmonk.app/docs/apis/campaigns/#post-apicampaigns
    json_data = {
        "name": title,
        "subject": title,
        "lists": get_listmonk_list_ids(),
        "content_type": "html",
        "body": body,
        "send_at": send_at,
        "altbody": html2text.html2text(body),
        "template_id": listmonk_template,
        "messenger": get_listmonk_messenger(),
        "type": "regular",
        "tags": ["listmonk-newsletter"],
        "archive": True,
    }

    response = httpx.post(
        f"{get_listmonk_url()}/api/campaigns",
        json=json_data,
        headers=get_listmonk_request_headers(),
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    response.raise_for_status()

    campaign_id = response.json()["data"]["id"]
    assert isinstance(campaign_id, int)
    return campaign_id


@retry(
    wait=wait_exponential(),
    stop=stop_after_attempt(MAX_RETRY_ATTEMPTS),
    retry=retry_if_exception(should_retry_http_error),
)
def send_tests(campaign_id: int, emails: list[str]) -> None:
    """
    Send a test campaign email; Listmonk requires every test email to belong to the campaign's list.
    """

    response = httpx.post(
        f"{get_listmonk_url()}/api/campaigns/{campaign_id}/test",
        json={"subscribers": emails},
        headers=get_listmonk_request_headers(),
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    response.raise_for_status()


@retry(
    wait=wait_exponential(),
    stop=stop_after_attempt(MAX_RETRY_ATTEMPTS),
    retry=retry_if_exception(should_retry_http_error),
)
def start_campaign(campaign_id: int) -> bool:
    response = httpx.put(
        f"{get_listmonk_url()}/api/campaigns/{campaign_id}/status",
        json={"status": "scheduled"},
        headers=get_listmonk_request_headers(),
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    response.raise_for_status()

    return response.status_code == 200


def render_email_content(
    new_entries: list[feedparser.FeedParserDict],
    github_summary: str | None,
    readwise_articles: list[ReadwiseArticle],
) -> str:
    data_dir = resolve_data_dir()
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(searchpath=str(data_dir)),
        autoescape=jinja2.select_autoescape(["html", "xml"]),
    )

    template = env.get_template(CONTENT_TEMPLATE_FILENAME)
    rendered_content = template.render(
        entries=new_entries,
        github_summary=github_summary,
        readwise_articles=readwise_articles,
    )

    inliner = css_inline.CSSInliner(keep_style_tags=True)
    return inliner.inline(rendered_content)


def select_new_feed_entries(
    feed_entries: list[feedparser.FeedParserDict],
    existing_links: list[str],
    first_run: bool,
) -> list[feedparser.FeedParserDict]:
    if first_run:
        log.info(
            "first run, including recent entries",
            count=min(FIRST_RUN_ENTRY_LIMIT, len(feed_entries)),
        )
        return list(feed_entries[-FIRST_RUN_ENTRY_LIMIT:] | fp.lmap(attach_og_image))

    known_links = set(existing_links)
    return list(
        feed_entries
        | fp.filter(lambda e: str(e.link) not in known_links)
        | fp.lmap(attach_og_image)
    )


def build_campaign_subject(
    default_title: str,
    new_entries: list[feedparser.FeedParserDict],
    github_summary_html: str | None,
) -> str:
    use_gemini_subject = config("LISTMONK_GEMINI_SUBJECT", cast=bool, default=False)
    if not use_gemini_subject:
        return default_title

    subject_entries = [build_subject_entry(entry) for entry in new_entries]
    return generate_subject_line(default_title, subject_entries, github_summary_html)


def persist_campaign_state(
    state: NewsletterState,
    first_run: bool,
    all_entry_links: list[str],
    new_entries: list[feedparser.FeedParserDict],
    github_checkpoint: str | None,
    readwise_checkpoint: ZonedDateTime | None,
    github_repo_checkpoints: dict[str, str] | None = None,
    state_path: Path | None = None,
) -> None:
    updated_links = (
        all_entry_links
        if first_run
        else merge_processed_links(state.processed_links, new_entries)
    )
    updated_repo_checkpoints = (
        state.github_repo_checkpoints
        if github_repo_checkpoints is None
        else github_repo_checkpoints
    )
    updated_state = NewsletterState(
        processed_links=updated_links,
        last_github_checked=github_checkpoint or state.last_github_checked,
        github_repo_checkpoints=updated_repo_checkpoints,
        last_readwise_checked=(
            readwise_checkpoint.format_iso()
            if readwise_checkpoint
            else state.last_readwise_checked
        ),
    )
    save_state(updated_state, state_path)


def format_dry_run_summary(
    subject_line: str,
    target_path: Path,
    github_result: GitHubSummaryResult,
    readwise_result: ReadwiseDigestResult,
) -> str:
    readwise_checkpoint = (
        readwise_result.checkpoint.format_iso()
        if readwise_result.checkpoint is not None
        else "unchanged"
    )
    github_checkpoint = github_result.checkpoint or "unchanged"
    github_checkpoint_detail = (
        f"floor checkpoint: {github_checkpoint},"
        f" repo checkpoints: {len(github_result.repo_checkpoints)}"
        if github_result.repo_checkpoints is not None
        and len(github_result.repo_checkpoints) > 0
        else f"next checkpoint: {github_checkpoint}"
    )

    lines = [
        f"Subject: {subject_line}",
        f"Preview written to: {target_path}",
        (
            f"GitHub: {github_result.included_count} included"
            f" ({github_result.remaining_count} remaining),"
            f" {github_checkpoint_detail}"
        ),
        (
            f"Readwise: {readwise_result.included_count} included"
            f" ({readwise_result.remaining_count} remaining),"
            f" next checkpoint: {readwise_checkpoint}"
        ),
    ]
    return "\n".join(lines)


def generate_campaign(
    dry_run: bool = False,
    output_path: Path | None = None,
) -> None:
    """
    Pull new RSS entries, build optional GitHub and Readwise sections, and schedule or preview the campaign.
    """

    rss_url = config("RSS_URL", cast=str)
    listmonk_title = config("LISTMONK_TITLE", cast=str)

    log.info("pulling feed", feed_url=rss_url)
    feed = feedparser.parse(rss_url)
    assert isinstance(feed, feedparser.FeedParserDict)

    # feedparser reports parse errors via bozo_exception instead of raising
    if "bozo_exception" in feed:
        log.error("feed parsing error", error=feed["bozo_exception"])
        return

    if not feed:
        log.error("feed is empty")
        return

    feed_entries = list(reversed(feed.entries))
    all_entry_links = [str(entry.link) for entry in feed_entries]

    state = load_state()
    first_run = not state.processed_links

    log.info(
        "checking for new feed entries",
        existing_entries=len(state.processed_links),
        feed_entries=len(feed_entries),
    )

    new_entries = select_new_feed_entries(
        feed_entries, state.processed_links, first_run
    )
    if not new_entries:
        log.info("no new entries found")
        return

    log.info("new entries found", count=len(new_entries))

    github_result = build_github_summary_html(state)
    readwise_result = build_readwise_articles(state)

    subject_line = build_campaign_subject(
        listmonk_title, new_entries, github_result.html
    )
    content = render_email_content(
        new_entries, github_result.html, readwise_result.articles
    )

    if dry_run:
        target_path = output_path or DEFAULT_PREVIEW_PATH
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(content, encoding="utf-8")
        log.info(
            "dry run preview written",
            subject=subject_line,
            path=target_path,
            github_included=github_result.included_count,
            github_remaining=github_result.remaining_count,
            readwise_included=readwise_result.included_count,
            readwise_remaining=readwise_result.remaining_count,
        )
        click.echo(
            format_dry_run_summary(
                subject_line=subject_line,
                target_path=target_path,
                github_result=github_result,
                readwise_result=readwise_result,
            )
        )
        return

    campaign_id = create_campaign(subject_line, content)
    send_successful = start_campaign(campaign_id)

    if not send_successful:
        return

    # TODO re-enable test email dispatch once Listmonk API test payload issue is resolved
    log.info("campaign scheduled successfully, updating state")
    persist_campaign_state(
        state=state,
        first_run=first_run,
        all_entry_links=all_entry_links,
        new_entries=new_entries,
        github_checkpoint=github_result.checkpoint,
        readwise_checkpoint=readwise_result.checkpoint,
        github_repo_checkpoints=github_result.repo_checkpoints,
    )


@click.command()
@click.version_option(version=__version__)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Render the digest to disk without calling Listmonk or updating state",
)
@click.option(
    "--output",
    "output_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Output HTML path for --dry-run (defaults to tmp/preview.html)",
)
def cli(dry_run: bool, output_path: Path | None) -> None:
    "Generate a newsletter campaign from new RSS articles and schedule it for sending"

    generate_campaign(dry_run=dry_run, output_path=output_path)

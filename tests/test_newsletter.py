"Unit tests for listmonk_newsletter helpers, state, and rendering"

from pathlib import Path

import feedparser
import httpx
import pytest
from click.testing import CliRunner
from whenever import SYSTEM_TZ, Instant

import listmonk_newsletter
from listmonk_newsletter import readwise, subject_generation, summarize_github
from listmonk_newsletter.readwise import (
    ReadwiseArticle,
    ReadwiseDocumentPayload,
    ReadwiseTagPayload,
    parse_readwise_article,
)
from listmonk_newsletter.state import NewsletterState, load_state, save_state
from listmonk_newsletter.summarize_github import (
    GitHubActivity,
    GitHubRelease,
    GitHubRepo,
    GitHubRepoPayload,
)


def _http_status_error(status_code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://listmonk.example/api/campaigns")
    response = httpx.Response(status_code, request=request)
    return httpx.HTTPStatusError("error", request=request, response=response)


def test_cli_help_and_version() -> None:
    runner = CliRunner()

    help_result = runner.invoke(listmonk_newsletter.cli, ["--help"])
    assert help_result.exit_code == 0
    assert "--dry-run" in help_result.output
    assert "--output" in help_result.output

    version_result = runner.invoke(listmonk_newsletter.cli, ["--version"])
    assert version_result.exit_code == 0
    assert listmonk_newsletter.__version__ in version_result.output


def test_should_retry_http_error() -> None:
    assert listmonk_newsletter.should_retry_http_error(ValueError("other")) is False
    assert (
        listmonk_newsletter.should_retry_http_error(httpx.ConnectTimeout("timeout"))
        is True
    )
    assert listmonk_newsletter.should_retry_http_error(_http_status_error(400)) is False
    assert listmonk_newsletter.should_retry_http_error(_http_status_error(401)) is False
    assert listmonk_newsletter.should_retry_http_error(_http_status_error(403)) is False
    assert listmonk_newsletter.should_retry_http_error(_http_status_error(404)) is False
    assert listmonk_newsletter.should_retry_http_error(_http_status_error(429)) is True
    assert listmonk_newsletter.should_retry_http_error(_http_status_error(500)) is True
    assert listmonk_newsletter.should_retry_http_error(_http_status_error(503)) is True


def test_parse_send_at_utc() -> None:
    formatted = listmonk_newsletter.parse_send_at_utc("2030-01-15 12:00:00 UTC")
    assert formatted == "2030-01-15T12:00:00Z"

    with pytest.raises(ValueError, match="LISTMONK_SEND_AT"):
        listmonk_newsletter.parse_send_at_utc("not a real date string xyz")


def test_append_track_link_to_html() -> None:
    raw_html = (
        '<p><a href="https://github.com/iloveitaly/demo">Demo</a> '
        '<a href="https://example.com/done@TrackLink">Done</a> '
        '<a href="mailto:test@example.com">Mail</a> '
        '<a href="#section">Anchor</a></p>'
    )
    result = listmonk_newsletter.append_track_link_to_html(raw_html)

    assert 'href="https://github.com/iloveitaly/demo@TrackLink"' in result
    assert 'href="https://example.com/done@TrackLink"' in result
    assert "@TrackLink@TrackLink" not in result
    assert 'href="mailto:test@example.com"' in result
    assert 'href="#section"' in result
    assert listmonk_newsletter.append_track_link_to_html("") == ""


def test_state_persistence_and_legacy_migration(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"

    assert load_state(state_path) == NewsletterState()

    (tmp_path / "processed_links.txt").write_text(
        "https://example.com/1\nhttps://example.com/2\n", encoding="utf-8"
    )
    (tmp_path / "last_github_checked.txt").write_text(
        "2026-01-01T00:00:00Z", encoding="utf-8"
    )
    (tmp_path / "last_readwise_checked.txt").write_text(
        "2026-01-02T00:00:00Z", encoding="utf-8"
    )

    migrated = load_state(state_path)
    assert migrated.processed_links == [
        "https://example.com/1",
        "https://example.com/2",
    ]
    assert migrated.last_github_checked == "2026-01-01T00:00:00Z"
    assert migrated.last_readwise_checked == "2026-01-02T00:00:00Z"

    save_state(migrated, state_path)
    assert state_path.exists()
    assert load_state(state_path) == migrated


def test_persist_campaign_state_and_merge_links(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"
    initial = NewsletterState(processed_links=["https://example.com/1"])
    entries = [
        feedparser.FeedParserDict({"link": "https://example.com/1"}),
        feedparser.FeedParserDict({"link": "https://example.com/2"}),
    ]
    now = Instant.parse_iso("2026-01-15T12:00:00Z").to_tz(SYSTEM_TZ)

    listmonk_newsletter.persist_campaign_state(
        state=initial,
        first_run=False,
        all_entry_links=["https://example.com/1", "https://example.com/2"],
        new_entries=entries,
        github_checkpoint="2026-01-15T12:00:00Z",
        readwise_checkpoint=now,
        state_path=state_path,
    )

    saved = load_state(state_path)
    assert saved.processed_links == [
        "https://example.com/1",
        "https://example.com/2",
    ]
    assert saved.last_github_checked == "2026-01-15T12:00:00Z"
    assert saved.last_readwise_checked == now.format_iso()


def test_read_last_github_checked() -> None:
    empty_state = NewsletterState()
    assert listmonk_newsletter.read_last_github_checked(empty_state, 7)

    populated_state = NewsletterState(last_github_checked="2026-01-01T00:00:00Z")
    assert (
        listmonk_newsletter.read_last_github_checked(populated_state, 7)
        == "2026-01-01T00:00:00Z"
    )


def test_render_email_content() -> None:
    entries = [
        feedparser.FeedParserDict(
            {
                "title": "Test Post",
                "link": "https://example.com/post",
                "description": "A short summary",
                "image": "https://example.com/image.png",
            }
        )
    ]
    articles = [
        ReadwiseArticle(
            id="abc123",
            url="https://example.com/article",
            title="Great Read",
            author="Author",
            word_count=1000,
            reading_progress=1.0,
            updated_at="2026-01-01T00:00:00Z",
            notes="Worth reading.",
            summary="Summary text.",
        )
    ]

    html = listmonk_newsletter.render_email_content(
        entries,
        '<h2>New Releases</h2><p><a href="https://github.com/iloveitaly/demo@TrackLink">Shipped v1.0</a></p>',
        articles,
    )

    assert "Test Post" in html
    assert "Great Read" in html
    assert "Shipped v1.0" in html
    assert "Unsubscribe" in html
    assert "Unsubcribe" not in html
    assert "https://github.com/iloveitaly@TrackLink" in html


def test_filter_releases_and_generate_summary_prompt() -> None:
    activity = GitHubActivity(
        new_repos=[
            GitHubRepo(
                name="brand-new",
                created_at="2026-01-10T00:00:00Z",
                description="A new library",
                url="https://github.com/iloveitaly/brand-new",
            )
        ],
        releases=[
            GitHubRelease(
                repo="brand-new",
                tag="v0.1.0",
                date="2026-01-10T01:00:00Z",
                name="v0.1.0",
                repo_url="https://github.com/iloveitaly/brand-new",
                url="https://github.com/iloveitaly/brand-new/releases/tag/v0.1.0",
                description="Initial release",
                owner="iloveitaly",
            ),
            GitHubRelease(
                repo="existing-repo",
                tag="v1.2.0",
                date="2026-01-11T00:00:00Z",
                name="v1.2.0",
                repo_url="https://github.com/iloveitaly/existing-repo",
                url="https://github.com/iloveitaly/existing-repo/releases/tag/v1.2.0",
                description="Added feature",
                owner="iloveitaly",
            ),
        ],
    )

    filtered = summarize_github.filter_releases_for_new_repos(activity)
    assert [r.repo for r in filtered.releases] == ["existing-repo"]

    prompt = summarize_github.generate_summary_prompt(activity, "iloveitaly")
    assert "brand-new" in prompt
    assert "existing-repo" in prompt
    assert "v0.1.0" not in prompt


def test_fetch_new_repos() -> None:
    cutoff = Instant.parse_iso("2026-01-05T00:00:00Z")
    repos = [
        GitHubRepoPayload(
            name="old-repo",
            created_at="2025-12-01T00:00:00Z",
            description="Old",
            html_url="https://github.com/user/old-repo",
        ),
        GitHubRepoPayload(
            name="new-repo",
            created_at="2026-01-10T00:00:00Z",
            description="New",
            html_url="https://github.com/user/new-repo",
        ),
    ]

    result = summarize_github.fetch_new_repos(cutoff, repos)
    assert [r.name for r in result] == ["new-repo"]


def test_subject_generation_formatting() -> None:
    entry = feedparser.FeedParserDict(
        {
            "title": "  My Title  ",
            "link": "https://example.com",
            "summary": "x" * 200,
        }
    )
    payload = subject_generation.build_subject_entry(entry)
    assert payload.title == "My Title"
    assert payload.link == "https://example.com"

    formatted = subject_generation.format_entries_for_prompt([payload])
    assert "My Title" in formatted
    assert "..." in formatted
    assert (
        subject_generation.format_entries_for_prompt([])
        == "- No articles in this digest."
    )
    assert (
        subject_generation.format_additional_context(None)
        == "- No additional context provided."
    )
    assert subject_generation.format_additional_context("  extra  ") == "extra"


def test_parse_readwise_article() -> None:
    cutoff = Instant.parse_iso("2026-01-10T00:00:00Z").to_tz(SYSTEM_TZ)
    after_ms = int(
        Instant.parse_iso("2026-01-12T00:00:00Z").timestamp(unit="millisecond")
    )
    before_ms = int(
        Instant.parse_iso("2026-01-01T00:00:00Z").timestamp(unit="millisecond")
    )

    doc_without_source = ReadwiseDocumentPayload(
        id="doc-1",
        url="https://read.readwise.io/read/doc-1",
        source_url=None,
        title="Uploaded PDF",
        reading_progress=1.0,
        updated_at="2026-01-12T00:00:00Z",
        summary="PDF summary",
        tags={"public": ReadwiseTagPayload(created=after_ms)},
    )
    parsed = parse_readwise_article(doc_without_source, "public", cutoff)
    assert parsed is not None
    assert parsed.url == "https://read.readwise.io/read/doc-1"

    doc_old_tag = ReadwiseDocumentPayload(
        id="doc-2",
        url="https://read.readwise.io/read/doc-2",
        source_url="https://example.com/old",
        title="Old Article",
        reading_progress=1.0,
        updated_at="2026-01-12T00:00:00Z",
        tags={"public": ReadwiseTagPayload(created=before_ms)},
    )
    assert parse_readwise_article(doc_old_tag, "public", cutoff) is None
    assert parse_readwise_article(doc_old_tag, "other", cutoff) is None


def test_readwise_retry_predicate() -> None:
    assert readwise.should_retry_readwise_error(httpx.ReadTimeout("timeout")) is True
    assert readwise.should_retry_readwise_error(_http_status_error(401)) is False
    assert readwise.should_retry_readwise_error(_http_status_error(429)) is True
    assert readwise.should_retry_readwise_error(_http_status_error(502)) is True

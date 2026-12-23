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
    limit_readwise_articles,
    parse_readwise_article,
)
from listmonk_newsletter.state import (
    ROOT_DIR,
    NewsletterState,
    load_state,
    resolve_data_dir,
    save_state,
)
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


def test_state_persistence(tmp_path: Path) -> None:
    state_path = tmp_path / "state.json"

    assert load_state(state_path) == NewsletterState()

    state_path.write_text("", encoding="utf-8")
    assert load_state(state_path) == NewsletterState()

    populated = NewsletterState(
        processed_links=[
            "https://example.com/1",
            "https://example.com/2",
        ],
        last_github_checked="2026-01-01T00:00:00Z",
        github_repo_checkpoints={
            "https://github.com/iloveitaly/demo": "2026-01-03T00:00:00Z"
        },
        last_readwise_checked="2026-01-02T00:00:00Z",
    )

    save_state(populated, state_path)
    assert state_path.exists()
    assert load_state(state_path) == populated


def test_resolve_data_dir_priority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom_dir = tmp_path / "custom-data"
    custom_dir.mkdir()
    monkeypatch.setenv("DATA_DIR", str(custom_dir))
    assert resolve_data_dir() == custom_dir.resolve()

    monkeypatch.delenv("DATA_DIR")
    cwd_with_data = tmp_path / "workspace"
    (cwd_with_data / "data").mkdir(parents=True)
    monkeypatch.chdir(cwd_with_data)
    assert resolve_data_dir() == (cwd_with_data / "data").resolve()

    empty_cwd = tmp_path / "empty-cwd"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)
    assert resolve_data_dir() == ROOT_DIR / "data"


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
        ),
        ReadwiseArticle(
            id="no-url",
            url=None,
            title="Forwarded Essay",
            reading_progress=1.0,
            updated_at="2026-01-02T00:00:00Z",
            notes="Great insight.",
        ),
    ]

    html = listmonk_newsletter.render_email_content(
        entries,
        '<h2>New Releases</h2><p><a href="https://github.com/iloveitaly/demo@TrackLink">Shipped v1.0</a></p>',
        articles,
    )

    assert "Test Post" in html
    assert "Great Read" in html
    assert ": Worth reading." in html
    assert "Forwarded Essay</strong>: Great insight." in html
    assert "mailto:" not in html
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
    assert parsed.url is None
    assert (
        parsed.tagged_at
        == Instant.parse_iso("2026-01-12T00:00:00Z").to_tz(SYSTEM_TZ).format_iso()
    )

    doc_forwarded_email = ReadwiseDocumentPayload(
        id="doc-email",
        url="https://read.readwise.io/new/read/doc-email",
        source_url="mailto:reader-forwarded-email/abc123",
        title="Forwarded Newsletter",
        reading_progress=1.0,
        updated_at="2026-01-12T00:00:00Z",
        notes="Thoughtful essay",
        tags={"public": ReadwiseTagPayload(created=after_ms)},
    )
    parsed_email = parse_readwise_article(doc_forwarded_email, "public", cutoff)
    assert parsed_email is not None
    assert parsed_email.url is None

    doc_public_source = ReadwiseDocumentPayload(
        id="doc-web",
        url="https://read.readwise.io/new/read/doc-web",
        source_url="https://example.com/public-post",
        title="Web Post",
        reading_progress=1.0,
        updated_at="2026-01-12T00:00:00Z",
        tags={"public": ReadwiseTagPayload(created=after_ms)},
    )
    parsed_web = parse_readwise_article(doc_public_source, "public", cutoff)
    assert parsed_web is not None
    assert parsed_web.url == "https://example.com/public-post"

    exact_ms = int(cutoff.to_instant().timestamp(unit="millisecond"))
    doc_at_cutoff = ReadwiseDocumentPayload(
        id="doc-exact",
        url="https://read.readwise.io/read/doc-exact",
        source_url="https://example.com/exact",
        title="Exact Boundary Article",
        reading_progress=1.0,
        updated_at="2026-01-10T00:00:00Z",
        tags={"public": ReadwiseTagPayload(created=exact_ms)},
    )
    assert parse_readwise_article(doc_at_cutoff, "public", cutoff) is None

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


def _make_readwise_doc(doc_id: str, tagged_iso: str) -> ReadwiseDocumentPayload:
    tagged_ms = int(Instant.parse_iso(tagged_iso).timestamp(unit="millisecond"))
    return ReadwiseDocumentPayload(
        id=doc_id,
        url=f"https://read.readwise.io/read/{doc_id}",
        source_url=f"https://example.com/{doc_id}",
        title=f"Article {doc_id}",
        reading_progress=1.0,
        updated_at=tagged_iso,
        notes="Great note",
        tags={"newsletter": ReadwiseTagPayload(created=tagged_ms)},
    )


def test_limit_readwise_articles_fifo_drain() -> None:
    docs = [
        _make_readwise_doc("a3", "2026-01-03T12:00:00Z"),
        _make_readwise_doc("a1", "2026-01-01T12:00:00Z"),
        _make_readwise_doc("a5", "2026-01-05T12:00:00Z"),
        _make_readwise_doc("a2", "2026-01-02T12:00:00Z"),
        _make_readwise_doc("a4", "2026-01-04T12:00:00Z"),
        _make_readwise_doc("a6", "2026-01-06T12:00:00Z"),
        _make_readwise_doc("a7", "2026-01-07T12:00:00Z"),
    ]

    initial_cutoff = Instant.parse_iso("2025-12-31T00:00:00Z").to_tz(SYSTEM_TZ)
    first_parsed = [
        article
        for doc in docs
        if (article := parse_readwise_article(doc, "newsletter", initial_cutoff))
        is not None
    ]

    first_batch, watermark = limit_readwise_articles(first_parsed, max_links=5)
    assert [article.id for article in first_batch] == ["a1", "a2", "a3", "a4", "a5"]
    assert watermark is not None
    assert watermark.to_instant() == Instant.parse_iso("2026-01-05T12:00:00Z")

    second_parsed = [
        article
        for doc in docs
        if (article := parse_readwise_article(doc, "newsletter", watermark)) is not None
    ]
    second_batch, second_watermark = limit_readwise_articles(second_parsed, max_links=5)
    assert [article.id for article in second_batch] == ["a6", "a7"]
    assert second_watermark is None


def _make_github_repo(name: str, created_at: str) -> GitHubRepo:
    return GitHubRepo(
        name=name,
        created_at=created_at,
        description=f"Repo {name}",
        url=f"https://github.com/iloveitaly/{name}",
    )


def _make_github_release(
    repo: str,
    tag: str,
    date: str,
    owner: str = "iloveitaly",
) -> GitHubRelease:
    repo_url = f"https://github.com/{owner}/{repo}"
    return GitHubRelease(
        repo=repo,
        tag=tag,
        date=date,
        name=tag,
        repo_url=repo_url,
        url=f"{repo_url}/releases/tag/{tag}",
        description=f"Release {tag}",
        owner=owner,
    )


def test_fetch_repo_releases_skips_prereleases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = (
        b"["
        b'{"tag_name":"v2.0.0-rc1","html_url":"https://github.com/u/r/releases/v2.0.0-rc1",'
        b'"published_at":"2026-01-12T00:00:00Z","prerelease":true},'
        b'{"tag_name":"v1.5.0","html_url":"https://github.com/u/r/releases/v1.5.0",'
        b'"published_at":"2026-01-11T00:00:00Z","prerelease":false},'
        b'{"tag_name":"v1.4.0-beta1","html_url":"https://github.com/u/r/releases/v1.4.0-beta1",'
        b'"published_at":"2026-01-10T00:00:00Z","prerelease":true},'
        b'{"tag_name":"v1.3.0","html_url":"https://github.com/u/r/releases/v1.3.0",'
        b'"published_at":"2026-01-09T00:00:00Z","prerelease":false}'
        b"]"
    )
    monkeypatch.setattr(summarize_github, "github_api_get_bytes", lambda _url: payload)

    cutoff = Instant.parse_iso("2026-01-10T00:00:00Z")
    releases = summarize_github._fetch_repo_releases_since("u/r", cutoff)

    assert [release.tag_name for release in releases] == ["v1.5.0"]


def test_limit_github_activity_consolidates_repo_releases_and_drains() -> None:
    all_new_repos = [
        _make_github_repo("repo-1", "2026-01-01T10:00:00Z"),
        _make_github_repo("repo-4", "2026-01-06T10:00:00Z"),
    ]
    all_releases = [
        _make_github_release("repo-1", "v0.1.0", "2026-01-02T10:00:00Z"),
        _make_github_release("repo-2", "v1.0.0", "2026-01-03T10:00:00Z"),
        _make_github_release("repo-2", "v1.1.0", "2026-01-04T10:00:00Z"),
        _make_github_release("repo-3", "v2.0.0", "2026-01-05T10:00:00Z"),
        # newer release on repo-2 must be consolidated into issue 1 instead of publishing stale v1.0/v1.1 alone
        _make_github_release("repo-2", "v1.2.0", "2026-01-07T10:00:00Z"),
        _make_github_release("repo-5", "v0.5.0", "2026-01-08T10:00:00Z", owner="other"),
    ]

    floor = Instant.parse_iso("2025-12-31T00:00:00Z")

    def _filter_pending(
        new_repos: list[GitHubRepo],
        releases: list[GitHubRelease],
        repo_checkpoints: dict[str, str],
    ) -> GitHubActivity:
        parsed = {url: Instant.parse_iso(ts) for url, ts in repo_checkpoints.items()}
        return GitHubActivity(
            new_repos=[
                repo
                for repo in new_repos
                if Instant.parse_iso(repo.created_at)
                > max(floor, parsed.get(repo.url, floor))
            ],
            releases=[
                release
                for release in releases
                if Instant.parse_iso(release.date)
                > max(floor, parsed.get(release.repo_url, floor))
            ],
        )

    # Issue 1: picks 2 oldest repos (repo-1, repo-2) and consolidates all pending releases of repo-2 up to v1.2.0
    first_limited = summarize_github.limit_github_activity(
        _filter_pending(all_new_repos, all_releases, {}), max_links=2
    )
    assert first_limited.truncated is True
    assert first_limited.included_repos == 2
    assert first_limited.total_repos == 5
    assert [repo.name for repo in first_limited.activity.new_repos] == ["repo-1"]
    assert [
        (release.repo, release.tag) for release in first_limited.activity.releases
    ] == [
        ("repo-1", "v0.1.0"),
        ("repo-2", "v1.0.0"),
        ("repo-2", "v1.1.0"),
        ("repo-2", "v1.2.0"),
    ]
    checkpoints = dict(first_limited.included_repo_checkpoints)
    assert Instant.parse_iso(
        checkpoints["https://github.com/iloveitaly/repo-1"]
    ) == Instant.parse_iso("2026-01-02T10:00:00Z")
    assert Instant.parse_iso(
        checkpoints["https://github.com/iloveitaly/repo-2"]
    ) == Instant.parse_iso("2026-01-07T10:00:00Z")

    # Mid-drain: repo-1 ships a brand-new release after its checkpoint, and deferred repo-3 ships v2.1.0
    all_releases.extend(
        [
            _make_github_release("repo-1", "v0.2.0", "2026-01-09T10:00:00Z"),
            _make_github_release("repo-3", "v2.1.0", "2026-01-10T10:00:00Z"),
        ]
    )

    # Issue 2: picks repo-3 (with v2.0.0 + v2.1.0 consolidated) and deferred new repo-4
    second_limited = summarize_github.limit_github_activity(
        _filter_pending(all_new_repos, all_releases, checkpoints), max_links=2
    )
    assert second_limited.truncated is True
    assert [repo.name for repo in second_limited.activity.new_repos] == ["repo-4"]
    assert [
        (release.repo, release.tag) for release in second_limited.activity.releases
    ] == [
        ("repo-3", "v2.0.0"),
        ("repo-3", "v2.1.0"),
    ]
    checkpoints.update(second_limited.included_repo_checkpoints)

    # Issue 3: drains remaining repo-5 and repo-1's new v0.2.0 release, clearing checkpoints
    third_limited = summarize_github.limit_github_activity(
        _filter_pending(all_new_repos, all_releases, checkpoints), max_links=2
    )
    assert third_limited.truncated is False
    assert third_limited.included_repo_checkpoints == {}
    assert third_limited.activity.new_repos == []
    assert [
        (release.repo, release.tag) for release in third_limited.activity.releases
    ] == [
        ("repo-5", "v0.5.0"),
        ("repo-1", "v0.2.0"),
    ]


def test_build_readwise_articles_respects_max_links_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("READWISE_API_TOKEN", "test-token")
    monkeypatch.setenv("READWISE_TAG", "newsletter")
    monkeypatch.setenv("READWISE_MAX_LINKS", "2")

    sample_articles = [
        ReadwiseArticle(
            id=f"art-{day}",
            url=f"https://example.com/{day}",
            title=f"Title {day}",
            reading_progress=1.0,
            updated_at=f"2026-01-0{day}T12:00:00Z",
            tagged_at=f"2026-01-0{day}T12:00:00Z",
        )
        for day in (3, 1, 2)
    ]
    monkeypatch.setattr(
        listmonk_newsletter,
        "get_readwise_articles",
        lambda **_: sample_articles,
    )

    result = listmonk_newsletter.build_readwise_articles(
        NewsletterState(last_readwise_checked="2025-12-31T00:00:00Z")
    )

    assert [article.id for article in result.articles] == ["art-1", "art-2"]
    assert result.included_count == 2
    assert result.total_count == 3
    assert result.remaining_count == 1
    assert result.checkpoint is not None
    assert result.checkpoint.to_instant() == Instant.parse_iso("2026-01-02T12:00:00Z")


def test_build_readwise_articles_advances_checkpoint_on_zero_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("READWISE_API_TOKEN", "test-token")
    monkeypatch.setenv("READWISE_TAG", "newsletter")
    monkeypatch.setattr(
        listmonk_newsletter,
        "get_readwise_articles",
        lambda **_: [],
    )

    previous_cutoff = Instant.parse_iso("2025-12-31T00:00:00Z")
    result = listmonk_newsletter.build_readwise_articles(
        NewsletterState(last_readwise_checked=previous_cutoff.format_iso())
    )

    assert result.articles == []
    assert result.included_count == 0
    assert result.remaining_count == 0
    assert result.checkpoint is not None
    assert result.checkpoint.to_instant() > previous_cutoff


def test_build_github_summary_html_respects_max_links_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "gh-token")
    monkeypatch.setenv("GOOGLE_API_KEY", "google-key")
    monkeypatch.setenv("GITHUB_USERNAME", "iloveitaly")
    monkeypatch.setenv("GITHUB_MAX_LINKS", "2")

    activity = GitHubActivity(
        new_repos=[
            _make_github_repo("alpha", "2026-01-01T10:00:00Z"),
            _make_github_repo("gamma", "2026-01-03T10:00:00Z"),
        ],
        releases=[
            _make_github_release("beta", "v1.0.0", "2026-01-02T10:00:00Z"),
        ],
    )
    captured_activities: list[GitHubActivity] = []

    monkeypatch.setattr(
        listmonk_newsletter,
        "fetch_github_activity",
        lambda _username, _last_checked, _repo_checkpoints=None: activity,
    )

    def _fake_prompt(act: GitHubActivity, _username: str) -> str:
        captured_activities.append(act)
        return "prompt"

    monkeypatch.setattr(listmonk_newsletter, "generate_summary_prompt", _fake_prompt)
    monkeypatch.setattr(
        listmonk_newsletter,
        "summarize_with_gemini",
        lambda _prompt: (
            "## New Projects\n\n* [alpha](https://github.com/iloveitaly/alpha)"
        ),
    )

    result = listmonk_newsletter.build_github_summary_html(
        NewsletterState(last_github_checked="2025-12-31T00:00:00Z")
    )

    assert result.html is not None
    assert "alpha@TrackLink" in result.html
    assert result.included_count == 2
    assert result.total_count == 3
    assert result.remaining_count == 1
    assert len(captured_activities) == 1
    assert [repo.name for repo in captured_activities[0].new_repos] == ["alpha"]
    assert [release.repo for release in captured_activities[0].releases] == ["beta"]
    assert result.checkpoint == "2025-12-31T00:00:00Z"
    assert result.repo_checkpoints is not None
    assert set(result.repo_checkpoints.keys()) == {
        "https://github.com/iloveitaly/alpha",
        "https://github.com/iloveitaly/beta",
    }
    assert Instant.parse_iso(
        result.repo_checkpoints["https://github.com/iloveitaly/alpha"]
    ) == Instant.parse_iso("2026-01-01T10:00:00Z")
    assert Instant.parse_iso(
        result.repo_checkpoints["https://github.com/iloveitaly/beta"]
    ) == Instant.parse_iso("2026-01-02T10:00:00Z")


def test_persist_campaign_state_updates_and_clears_github_repo_checkpoints(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "state.json"
    initial = NewsletterState(
        processed_links=["https://example.com/1"],
        last_github_checked="2025-12-31T00:00:00Z",
    )
    entries = [feedparser.FeedParserDict({"link": "https://example.com/2"})]

    listmonk_newsletter.persist_campaign_state(
        state=initial,
        first_run=False,
        all_entry_links=["https://example.com/1", "https://example.com/2"],
        new_entries=entries,
        github_checkpoint="2025-12-31T00:00:00Z",
        readwise_checkpoint=None,
        github_repo_checkpoints={
            "https://github.com/iloveitaly/alpha": "2026-01-01T10:00:00Z"
        },
        state_path=state_path,
    )
    mid_state = load_state(state_path)
    assert mid_state.github_repo_checkpoints == {
        "https://github.com/iloveitaly/alpha": "2026-01-01T10:00:00Z"
    }

    # clearing checkpoints when backlog drains
    listmonk_newsletter.persist_campaign_state(
        state=mid_state,
        first_run=False,
        all_entry_links=["https://example.com/1", "https://example.com/2"],
        new_entries=[],
        github_checkpoint="2026-01-15T12:00:00Z",
        readwise_checkpoint=None,
        github_repo_checkpoints={},
        state_path=state_path,
    )
    drained_state = load_state(state_path)
    assert drained_state.last_github_checked == "2026-01-15T12:00:00Z"
    assert drained_state.github_repo_checkpoints == {}


def test_format_dry_run_summary(tmp_path: Path) -> None:
    readwise_checkpoint = Instant.parse_iso("2026-01-05T12:00:00Z").to_tz(SYSTEM_TZ)
    github_result = listmonk_newsletter.GitHubSummaryResult(
        html="<p>summary</p>",
        checkpoint="2025-12-31T00:00:00Z",
        repo_checkpoints={
            "https://github.com/iloveitaly/repo-1": "2026-01-02T10:00:00Z",
            "https://github.com/iloveitaly/repo-2": "2026-01-08T10:00:00Z",
        },
        included_count=8,
        total_count=12,
    )
    readwise_result = listmonk_newsletter.ReadwiseDigestResult(
        articles=[
            ReadwiseArticle(
                id="art-1",
                url="https://example.com/1",
                title="Title 1",
                reading_progress=1.0,
                updated_at="2026-01-05T12:00:00Z",
            )
        ],
        checkpoint=readwise_checkpoint,
        total_count=6,
    )

    output = listmonk_newsletter.format_dry_run_summary(
        subject_line="Latest Post",
        target_path=tmp_path / "preview.html",
        github_result=github_result,
        readwise_result=readwise_result,
    )

    assert "Subject: Latest Post" in output
    assert (
        "GitHub: 8 included (4 remaining), floor checkpoint: 2025-12-31T00:00:00Z, repo checkpoints: 2"
        in output
    )
    assert (
        f"Readwise: 1 included (5 remaining), next checkpoint: {readwise_checkpoint.format_iso()}"
        in output
    )

    empty_output = listmonk_newsletter.format_dry_run_summary(
        subject_line="Latest Post",
        target_path=tmp_path / "preview.html",
        github_result=listmonk_newsletter.GitHubSummaryResult(),
        readwise_result=listmonk_newsletter.ReadwiseDigestResult(),
    )
    assert (
        "GitHub: 0 included (0 remaining), next checkpoint: unchanged" in empty_output
    )
    assert (
        "Readwise: 0 included (0 remaining), next checkpoint: unchanged" in empty_output
    )


def test_listmonk_messenger_config_and_campaign_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LISTMONK_MESSENGER", raising=False)
    assert listmonk_newsletter.get_listmonk_messenger() == "email"

    monkeypatch.setenv("LISTMONK_MESSENGER", "email-mikebianco")
    monkeypatch.setenv("LISTMONK_URL", "https://listmonk.example")
    monkeypatch.setenv("LISTMONK_USERNAME", "api-user")
    monkeypatch.setenv("LISTMONK_API_TOKEN", "api-token")
    monkeypatch.setenv("LISTMONK_SEND_AT", "")
    monkeypatch.setenv("LISTMONK_TEMPLATE", "4")
    assert listmonk_newsletter.get_listmonk_messenger() == "email-mikebianco"

    captured: dict[str, object] = {}

    def _fake_post(url: str, **kwargs: object) -> httpx.Response:
        captured["url"] = url
        captured["json"] = kwargs.get("json")
        request = httpx.Request("POST", url)
        return httpx.Response(200, json={"data": {"id": 42}}, request=request)

    monkeypatch.setattr(listmonk_newsletter.httpx, "post", _fake_post)

    campaign_id = listmonk_newsletter.create_campaign("Test Title", "<p>Hello</p>")
    assert campaign_id == 42
    assert captured["url"] == "https://listmonk.example/api/campaigns"
    payload = captured["json"]
    assert isinstance(payload, dict)
    assert payload.get("messenger") == "email-mikebianco"

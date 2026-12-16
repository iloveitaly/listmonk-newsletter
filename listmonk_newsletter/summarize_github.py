from pathlib import Path

import click
import httpx
from decouple import config
from jinja2 import Template
from pydantic import BaseModel, Field, TypeAdapter
from pydantic_ai import Agent
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.providers.google import GoogleProvider
from structlog_config import configure_logger
from whenever import SYSTEM_TZ, Instant

log = configure_logger()

GITHUB_API_BASE_URL = "https://api.github.com"
GITHUB_ACCEPT_HEADER = "application/vnd.github.v3+json"
HTTP_TIMEOUT_SECONDS = 30.0
REPOS_PER_PAGE = 100
DEFAULT_GEMINI_MODEL = "gemini-flash-latest"
DEFAULT_AI_RETRIES = 10


class GitHubOwnerPayload(BaseModel):
    login: str


class GitHubRepoPayload(BaseModel):
    name: str
    full_name: str = ""
    html_url: str
    description: str | None = None
    fork: bool = False
    created_at: str = ""
    owner: GitHubOwnerPayload | None = None


class GitHubReleasePayload(BaseModel):
    tag_name: str
    name: str | None = None
    html_url: str
    body: str | None = None
    published_at: str | None = None


class GitHubCommitItemPayload(BaseModel):
    repository: GitHubRepoPayload | None = None


class GitHubCommitSearchPayload(BaseModel):
    items: list[GitHubCommitItemPayload] = Field(default_factory=list)


class GitHubRelease(BaseModel):
    repo: str
    tag: str
    date: str
    name: str
    repo_url: str
    url: str
    description: str
    owner: str


class GitHubRepo(BaseModel):
    name: str
    created_at: str
    description: str
    url: str


class GitHubActivity(BaseModel):
    releases: list[GitHubRelease] = Field(default_factory=list)
    new_repos: list[GitHubRepo] = Field(default_factory=list)


class GitHubActivityEvent(BaseModel):
    timestamp_iso: str
    repo_url: str
    item_kind: int
    item_key: str
    repo: GitHubRepo | None = None
    release: GitHubRelease | None = None


_REPO_LIST_ADAPTER = TypeAdapter(list[GitHubRepoPayload])
_RELEASE_LIST_ADAPTER = TypeAdapter(list[GitHubReleasePayload])


def get_headers() -> dict[str, str]:
    token = config("GITHUB_TOKEN", default=None)
    headers: dict[str, str] = {"Accept": GITHUB_ACCEPT_HEADER}
    if token is not None and token:
        headers["Authorization"] = f"token {token}"
    return headers


def github_api_get_bytes(url: str) -> bytes:
    resp = httpx.get(url, headers=get_headers(), timeout=HTTP_TIMEOUT_SECONDS)
    resp.raise_for_status()
    return resp.content


def summarize_with_gemini(prompt: str) -> str:
    """
    Send a prompt to Google Gemini via pydantic-ai and return the generated text.
    """

    api_key = config("GOOGLE_API_KEY", default=None)
    if api_key is None or not api_key:
        raise RuntimeError("GOOGLE_API_KEY must be set when using --summarize")

    model_name = config("GEMINI_MODEL", default=DEFAULT_GEMINI_MODEL)
    ai_retries = config("AI_RETRIES", cast=int, default=DEFAULT_AI_RETRIES)

    log.info("requesting gemini summary", model=model_name)
    log.debug("gemini summary prompt", prompt=prompt)

    provider = GoogleProvider(api_key=api_key)
    model = GoogleModel(model_name, provider=provider)
    agent = Agent(
        model,
        output_type=str,
        retries=ai_retries,
    )

    result = agent.run_sync(prompt)

    log.info("gemini summary received")
    return result.output


def fetch_all_repos(username: str) -> list[GitHubRepoPayload]:
    """
    Fetch all non-fork repositories with a non-empty description for a GitHub user.
    """

    log.info("fetching all repos", username=username)
    repos: list[GitHubRepoPayload] = []
    page = 1

    while True:
        url = (
            f"{GITHUB_API_BASE_URL}/users/{username}/repos"
            f"?per_page={REPOS_PER_PAGE}&page={page}"
        )
        page_repos = _REPO_LIST_ADAPTER.validate_json(github_api_get_bytes(url))
        if not page_repos:
            break

        repos.extend(
            repo
            for repo in page_repos
            if not repo.fork and (repo.description or "").strip()
        )
        page += 1

    log.info("all repos fetched", count=len(repos), username=username)
    return repos


def _fetch_repo_releases_since(
    repo_full_name: str, last_checked: Instant
) -> list[GitHubReleasePayload]:
    recent: list[GitHubReleasePayload] = []
    page = 1

    while True:
        url = (
            f"{GITHUB_API_BASE_URL}/repos/{repo_full_name}/releases"
            f"?per_page={REPOS_PER_PAGE}&page={page}"
        )
        page_releases = _RELEASE_LIST_ADAPTER.validate_json(github_api_get_bytes(url))
        if not page_releases:
            break

        reached_cutoff = False
        for release in page_releases:
            # draft releases have no published_at timestamp
            if release.published_at is None or not release.published_at:
                continue

            release_date = Instant.parse_iso(release.published_at)
            if release_date <= last_checked:
                reached_cutoff = True
                break

            recent.append(release)

        if reached_cutoff or len(page_releases) < REPOS_PER_PAGE:
            break

        page += 1

    return recent


def fetch_releases(
    username: str, last_checked: Instant, repos: list[GitHubRepoPayload]
) -> list[GitHubRelease]:
    """
    Fetch published releases created after last_checked across the user's repositories.
    """

    log.info("fetching releases", username=username)
    releases: list[GitHubRelease] = []

    for repo in repos:
        repo_full_name = repo.full_name or f"{username}/{repo.name}"
        repo_releases = _fetch_repo_releases_since(repo_full_name, last_checked)

        for release in repo_releases:
            assert release.published_at is not None
            releases.append(
                GitHubRelease(
                    repo=repo.name,
                    tag=release.tag_name,
                    date=release.published_at,
                    name=release.name or release.tag_name,
                    repo_url=repo.html_url,
                    url=release.html_url,
                    description=release.body or "No description",
                    owner=username,
                )
            )

    log.info("releases fetched", count=len(releases), username=username)
    return releases


def fetch_contributed_repos(
    username: str, last_checked: Instant
) -> list[GitHubRepoPayload]:
    """
    Find repositories owned by others where the user has authored commits since last_checked.

    GitHub does not provide an API to search release notes across all repositories, so we
    search authored commits first and then inspect releases on those repositories.
    """

    log.info("fetching repos with user commits", username=username)
    last_checked_date = last_checked.format_iso().split("T")[0]
    # inclusive date search avoids missing same-day commits after a mid-day watermark; releases filter by exact timestamp
    search_url = (
        f"{GITHUB_API_BASE_URL}/search/commits"
        f"?q=author:{username}+committer-date:>={last_checked_date}"
        f"&per_page={REPOS_PER_PAGE}"
    )

    payload = GitHubCommitSearchPayload.model_validate_json(
        github_api_get_bytes(search_url)
    )

    seen_repos: set[str] = set()
    repos: list[GitHubRepoPayload] = []

    for commit in payload.items:
        repo = commit.repository
        if repo is None or repo.owner is None:
            continue

        if repo.owner.login == username or repo.full_name in seen_repos:
            continue

        seen_repos.add(repo.full_name)
        repos.append(repo)

    log.info("repos with user commits found", count=len(repos), username=username)
    return repos


def fetch_cross_user_releases(
    username: str, last_checked: Instant, repos: list[GitHubRepoPayload]
) -> list[GitHubRelease]:
    """
    Fetch releases from contributed repositories whose release body mentions the user.
    """

    log.info("fetching cross-user releases mentioning user", username=username)
    releases: list[GitHubRelease] = []
    username_lower = username.lower()

    for repo in repos:
        repo_releases = _fetch_repo_releases_since(repo.full_name, last_checked)
        owner_login = repo.owner.login if repo.owner else ""

        for release in repo_releases:
            release_body = (release.body or "").lower()
            if (
                username_lower not in release_body
                and f"@{username_lower}" not in release_body
            ):
                continue

            assert release.published_at is not None
            releases.append(
                GitHubRelease(
                    repo=repo.name,
                    tag=release.tag_name,
                    date=release.published_at,
                    name=release.name or release.tag_name,
                    repo_url=repo.html_url,
                    url=release.html_url,
                    description=release.body or "No description",
                    owner=owner_login,
                )
            )

    log.info("cross-user releases fetched", count=len(releases), username=username)
    return releases


def fetch_new_repos(
    last_checked: Instant, repos: list[GitHubRepoPayload]
) -> list[GitHubRepo]:
    log.info("fetching new repos")
    new_repos: list[GitHubRepo] = []

    for repo in repos:
        if not repo.created_at:
            continue

        created_date = Instant.parse_iso(repo.created_at)
        if created_date <= last_checked:
            continue

        new_repos.append(
            GitHubRepo(
                name=repo.name,
                created_at=repo.created_at,
                description=repo.description or "No description",
                url=repo.html_url,
            )
        )

    log.info("new repos fetched", count=len(new_repos))
    return new_repos


def fetch_github_activity(username: str, last_checked: str) -> GitHubActivity:
    log.info("fetching github activity", username=username, last_checked=last_checked)
    last_checked_dt = Instant.parse_iso(last_checked)

    repos = fetch_all_repos(username)
    user_releases = fetch_releases(username, last_checked_dt, repos)

    contributed_repos = fetch_contributed_repos(username, last_checked_dt)
    cross_user_releases = fetch_cross_user_releases(
        username, last_checked_dt, contributed_repos
    )

    all_releases = [*user_releases, *cross_user_releases]
    activity = GitHubActivity(
        releases=all_releases,
        new_repos=fetch_new_repos(last_checked_dt, repos),
    )

    log.info(
        "github activity fetched", username=username, total_releases=len(all_releases)
    )
    return activity


def _collect_activity_events(activity: GitHubActivity) -> list[GitHubActivityEvent]:
    events: list[GitHubActivityEvent] = [
        GitHubActivityEvent(
            timestamp_iso=repo.created_at,
            repo_url=repo.url,
            item_kind=0,
            item_key=repo.name,
            repo=repo,
        )
        for repo in activity.new_repos
    ]
    events.extend(
        GitHubActivityEvent(
            timestamp_iso=release.date,
            repo_url=release.repo_url,
            item_kind=1,
            item_key=release.tag,
            release=release,
        )
        for release in activity.releases
    )
    events.sort(
        key=lambda event: (
            Instant.parse_iso(event.timestamp_iso),
            event.item_kind,
            event.repo_url,
            event.item_key,
        )
    )
    return events


def count_distinct_repos(activity: GitHubActivity) -> int:
    return len(
        {
            *(repo.url for repo in activity.new_repos),
            *(release.repo_url for release in activity.releases),
        }
    )


def limit_github_activity(
    activity: GitHubActivity,
    max_links: int,
) -> tuple[GitHubActivity, Instant | None]:
    """
    Cap GitHub activity to max_links distinct repositories oldest-first and return a watermark when truncated.
    """

    assert max_links > 0

    events = _collect_activity_events(activity)
    if not events:
        return activity, None

    included_repo_urls: set[str] = set()
    selected_repos: list[GitHubRepo] = []
    selected_releases: list[GitHubRelease] = []
    last_included_timestamp: Instant | None = None
    truncated = False

    for event in events:
        if event.repo_url not in included_repo_urls:
            if len(included_repo_urls) >= max_links:
                truncated = True
                break

            included_repo_urls.add(event.repo_url)

        if event.repo is not None:
            selected_repos.append(event.repo)

        if event.release is not None:
            selected_releases.append(event.release)

        last_included_timestamp = Instant.parse_iso(event.timestamp_iso)

    limited = GitHubActivity(
        releases=selected_releases,
        new_repos=selected_repos,
    )
    if not truncated:
        return limited, None

    assert last_included_timestamp is not None
    total_repos = len({event.repo_url for event in events})
    log.info(
        "github activity limited",
        total_repos=total_repos,
        included_repos=len(included_repo_urls),
        max_links=max_links,
        watermark=last_included_timestamp.format_iso(),
    )
    return limited, last_included_timestamp


def filter_releases_for_new_repos(activity: GitHubActivity) -> GitHubActivity:
    new_repo_urls = {repo.url for repo in activity.new_repos}
    filtered_releases = [
        release
        for release in activity.releases
        if release.repo_url not in new_repo_urls
    ]

    removed = len(activity.releases) - len(filtered_releases)
    if removed:
        log.info("filtered releases overlapping new repos", removed=removed)

    return GitHubActivity(
        releases=filtered_releases,
        new_repos=list(activity.new_repos),
    )


def generate_summary_prompt(
    activity: GitHubActivity, username: str = "iloveitaly"
) -> str:
    """
    Render the Gemini prompt summarizing recent GitHub releases and newly created repositories.
    """

    log.debug("generating summary prompt")
    filtered_activity = filter_releases_for_new_repos(activity)
    template_str = """

You are an expert newsletter writer specializing in concise and engaging summaries of GitHub activity:

* Summarize the following GitHub activity for my personal developer-focused technology email newsletter.
* Keep the tone friendly, casual yet professional, and highlight key updates in a concise manner.
* Include sections for new releases and new repositories. If there are no updates in a section, note that explicitly.
* If there is an entry in new releases and new repositories, omit it from new releases.
* Do not include release dates in the summary.
* Link to the repositories and releases using markdown format.
* You can assume that elsewhere in the newsletter we've already introduced the user to the newsletter and added a signoff.
  * Do not include general information like "Hey there, newsletter crew! Here's the latest scoop on my GitHub activity, packed with exciting updates from the past couple of months."
* Write an intro that gives a 1-2 sentence overview of the activity.
* Avoid fluff, filler phrases, and unnecessary adjectives.
* Use `## New Projects` and `## New Releases` as the section headers.
* No horizontal lines.
* Write in the 1st person.
* When multiple releases exist for the same repository, consolidate them into a single entry that summarizes all the changes across those releases.
* For consolidated releases, mention the version range (e.g., "v1.2.0 to v1.5.0") or note that there were multiple releases.

Write a summary that is clear, concise, and suitable for a newsletter audience.

<ExampleSummary>
```markdown
Some major feature additions in existing libraries, particularly in
data modeling and logging tools, alongside the launch of six focused new
projects.

## New Projects

* [beautiful-traceback](https://github.com/iloveitaly/beautiful-traceback): Beautiful, readable Python tracebacks with colors and formatting.
* [cloudflare-analytics](https://github.com/iloveitaly/cloudflare-analytics): A client for the Cloudflare Analytics GraphQL API.

## New Releases

* [activemodel](https://github.com/iloveitaly/activemodel) (v2.1.0 to v2.3.0). Three releases with significant improvements: added new query methods including efficient `exists()` and `sample()` functions, improved type safety, and enhanced documentation.
* [aiautocommit](https://github.com/iloveitaly/aiautocommit). Integrated difftastic for structured diff visualization.
```
</ExampleSummary>

Below is the GitHub activity data to summarize.

---

## New Releases
{% if activity.releases %}
{% for release in activity.releases %}
- [{{ release.name }}]({{ release.url }}) in Repository: [{% if release.owner != username %}{{ release.owner }}/{% endif %}{{ release.repo }}]({{ release.repo_url }}) (Tag: {{ release.tag }}), Published: {{ release.date }}
  Description:
  ```markdown
  {{ release.description }}
  ```
{% endfor %}
{% else %}
- No new releases.
{% endif %}

## New Repositories
{% if activity.new_repos %}
{% for repo in activity.new_repos %}
- Repository: [{{ repo.name }}]({{ repo.url }}), Created: {{ repo.created_at }}, Description: {{ repo.description }}
{% endfor %}
{% else %}
- No new repositories.
{% endif %}
"""
    template = Template(template_str)
    prompt = template.render(activity=filtered_activity, username=username)
    assert isinstance(prompt, str)

    log.debug("summary prompt generated")
    return prompt


@click.command()
@click.option("--username", default="iloveitaly")
@click.option("--days", default=60, type=int)
@click.option("--output-file", default=None, type=str)
@click.option(
    "--summarize",
    is_flag=True,
    help="Send the prompt to Gemini and output the summary",
)
def main(
    username: str,
    days: int,
    output_file: str | None,
    summarize: bool,
) -> None:
    last_checked = Instant.now().to_tz(SYSTEM_TZ).add(days=-days).format_iso()
    activity = fetch_github_activity(username, last_checked)
    prompt = generate_summary_prompt(activity, username)

    if summarize:
        summary = summarize_with_gemini(prompt)
        if output_file is not None and output_file:
            Path(output_file).write_text(summary, encoding="utf-8")
            return

        click.echo(summary)
        return

    if output_file is not None and output_file:
        Path(output_file).write_text(prompt, encoding="utf-8")
        return

    click.echo(prompt)


if __name__ == "__main__":
    main()

from pathlib import Path

import click
import feedparser
from decouple import config
from pydantic import BaseModel
from structlog_config import configure_logger

from .summarize_github import summarize_with_gemini

log = configure_logger()

MAX_SUMMARY_SNIPPET_LENGTH = 160
MAX_SUBJECT_LENGTH = 60
TRUNCATED_SUBJECT_PREFIX_LENGTH = 57


class SubjectEntry(BaseModel):
    title: str
    link: str
    summary: str


def build_subject_entry(entry: feedparser.FeedParserDict) -> SubjectEntry:
    title = str(entry.get("title", "")).strip()
    link = str(entry.get("link", "")).strip()
    summary = str(entry.get("summary", "") or entry.get("description", "")).strip()

    return SubjectEntry(title=title, link=link, summary=summary)


def format_entries_for_prompt(entries: list[SubjectEntry]) -> str:
    if not entries:
        return "- No articles in this digest."

    lines: list[str] = []

    for entry in entries:
        title = entry.title.strip()
        link = entry.link.strip()
        summary = entry.summary.strip()

        snippet = summary[:MAX_SUMMARY_SNIPPET_LENGTH]
        if len(summary) > MAX_SUMMARY_SNIPPET_LENGTH:
            snippet = f"{snippet}..."

        suffix = f": {snippet}" if snippet else ""
        if link:
            lines.append(f"- {title} ({link}){suffix}")
            continue

        lines.append(f"- {title}{suffix}")

    return "\n".join(lines)


def format_additional_context(additional_context: str | None) -> str:
    if additional_context is None or not additional_context:
        return "- No additional context provided."

    return additional_context.strip()


def generate_subject_line(
    title: str,
    entries: list[SubjectEntry],
    additional_context: str | None,
) -> str:
    """
    Generate a concise newsletter subject line using Gemini based on entries and optional context.
    """

    entries_block = format_entries_for_prompt(entries)
    context_block = format_additional_context(additional_context)

    prompt = f"""
You are a no-nonsense marketing copywriter for a personal developer-focused technology newsletter.

Write a single email subject line (max {MAX_SUBJECT_LENGTH} characters) based on the <NewsletterContent>.

**Priorities:**
1. The subject MUST mention the primary Article title.
2. If space permits (under {MAX_SUBJECT_LENGTH} chars), append the name of the most significant software release (prioritize v1.0.0 releases or new projects).

**Style Guidelines:**
- Format: Title Case.
- No emojis. No trailing punctuation.
- No "fluff" words (e.g., "Deep Dive", "My Thoughts", "Update").
- Direct and noun-heavy.
- Connect ideas with "&" or "+" to save space.

**Input Analysis:**
- Ignore "What I've been reading."
- Ignore minor bug fixes or patch releases (e.g., v0.2.9).

<Examples>
- The Future of AI & TypeScript Templates
</Examples>

<NewsletterContent>
Newsletter title: {title}

Articles included in this issue:
{entries_block}

Additional context, notes, or commentary to consider:
{context_block}
</NewsletterContent>
"""

    log.debug("subject generation prompt", prompt=prompt)

    subject = summarize_with_gemini(prompt).strip()
    first_line = subject.splitlines()[0].strip()

    if len(first_line) > MAX_SUBJECT_LENGTH:
        first_line = first_line[:TRUNCATED_SUBJECT_PREFIX_LENGTH].rstrip() + "..."

    log.info("generated gemini subject", subject=first_line)

    return first_line


@click.command()
@click.option("--rss-url", default=None, type=str)
@click.option("--count", default=5, type=int)
@click.option("--context-file", default=None, type=click.Path(path_type=Path))
@click.option("--newsletter-title", default=None, type=str)
def main(
    rss_url: str | None,
    count: int,
    context_file: Path | None,
    newsletter_title: str | None,
) -> None:
    rss = rss_url or config("RSS_URL", default=None)
    if rss is None or not rss:
        raise click.UsageError("Provide --rss-url or set RSS_URL")

    title = newsletter_title or config("LISTMONK_TITLE", default="Newsletter")

    feed = feedparser.parse(rss)
    if not feed or not feed.entries:
        raise click.ClickException("Feed returned no entries")

    entries = [build_subject_entry(entry) for entry in feed.entries[:count]]

    additional_context = None
    if context_file:
        additional_context = context_file.read_text(encoding="utf-8").strip()

    subject = generate_subject_line(title, entries, additional_context)

    click.echo(subject)


if __name__ == "__main__":
    main()

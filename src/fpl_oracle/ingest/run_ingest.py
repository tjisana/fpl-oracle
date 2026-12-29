"""End-to-end transcript ingestion runner.

For a handful of creators from the roster registry, lists each creator's
most recent uploads and fetches+saves a transcript for one of them (falling
back to the next-most-recent video if the newest one has no transcript
available). Run as:

    uv run python -m fpl_oracle.ingest.run_ingest
"""

from __future__ import annotations

import sys
from collections import Counter

from pydantic import BaseModel
from rich.console import Console
from rich.table import Table

from fpl_oracle.ingest.sourcing import (
    DEFAULT_TRANSCRIPT_SOURCE,
    SOURCE_ARG_HELP,
    TRANSCRIPT_SOURCES,
    TranscriptSource,
    fetch_transcript_from,
)
from fpl_oracle.ingest.transcripts import Transcript, save_transcript
from fpl_oracle.ingest.youtube_client import (
    VideoInfo,
    YouTubeApiError,
    get_video_durations,
    list_recent_videos,
)
from fpl_oracle.roster.models import Creator, CreatorStatus, ExtraSource
from fpl_oracle.roster.registry import REGISTRY

TARGET_TRANSCRIPT_COUNT = 3
VIDEOS_PER_CHANNEL = 10

# Below this, a video is treated as a YouTube Short, not pick content, and
# is dropped from selection regardless of title — carry-over design
# decision from the Phase 1 design review. 180s is generous (a genuine
# Short is capped at 60-183s depending on when it was uploaded); the goal
# is only to keep obvious Shorts out, not to second-guess borderline
# longer clips.
MIN_DURATION_S = 180

console = Console()


class IngestedTranscript(BaseModel):
    creator: Creator
    video: VideoInfo
    transcript: Transcript
    saved_path: str


def eligible_creators(registry: list[Creator]) -> list[Creator]:
    """Creators eligible for ingestion: sole owner of their channel_id, OR
    has a `title_filter` (attributable slice of a shared channel), OR is
    `channel_primary` (ingests a shared channel's unclaimed videos). A
    co-host on a shared channel with neither (e.g. Zophar, Lateriser on The
    FPL Wire) is excluded — their content flows in via the channel's
    primary instead. Ordered Tier.CORE first, then registry order (stable
    sort preserves ties within a tier).

    Only `CreatorStatus.ACTIVE` creators are eligible: RETIRED ones are
    gone for good and RESERVE ones wait for the fallback pass (see
    `reserve_creators`). A shared channel's co-host count still includes
    inactive members, so a channel does not silently become "sole-owned"
    because its other host was retired."""
    with_channel = [c for c in registry if c.channel_id is not None]
    channel_counts = Counter(c.channel_id for c in with_channel)
    eligible = [
        c
        for c in with_channel
        if c.status == CreatorStatus.ACTIVE
        and (channel_counts[c.channel_id] == 1 or c.title_filter is not None or c.channel_primary)
    ]
    return sorted(eligible, key=lambda c: c.tier)


def reserve_creators(registry: list[Creator]) -> list[Creator]:
    """Creators held back for the "when there's nothing else" pass: same
    channel rules as `eligible_creators`, but `CreatorStatus.RESERVE`.
    Nothing calls this on a normal run yet — the fallback (extract these
    only when the active group under-delivers) is the ROADMAP follow-up."""
    with_channel = [c for c in registry if c.channel_id is not None]
    channel_counts = Counter(c.channel_id for c in with_channel)
    return [
        c
        for c in with_channel
        if c.status == CreatorStatus.RESERVE
        and (channel_counts[c.channel_id] == 1 or c.title_filter is not None or c.channel_primary)
    ]


def videos_for_creator(
    creator: Creator,
    co_creators_on_channel: list[Creator],
    videos: list[VideoInfo],
) -> list[VideoInfo]:
    """Attribute a shared channel's videos to `creator`, per the design in
    `roster.models.Creator`:

    - If `creator` has a `title_filter`: a video belongs to them iff their
      filter matches its title (case-insensitive substring) AND no other
      `co_creators_on_channel` filter also matches — a title matching two+
      personas' filters is ambiguous and goes to nobody.
    - Elif `creator` is `channel_primary`: they get every video that no
      co-creator's `title_filter` claims.
    - Otherwise (no co-creators sharing the channel, i.e. a sole owner):
      every video belongs to them, unfiltered.

    Pure function — no I/O — so it's unit-testable without hitting the
    YouTube API.
    """
    if creator.title_filter is not None:
        needle = creator.title_filter.lower()
        other_needles = [
            c.title_filter.lower() for c in co_creators_on_channel if c.title_filter is not None
        ]
        return [
            v
            for v in videos
            if needle in v.title.lower()
            and not any(other in v.title.lower() for other in other_needles)
        ]

    if creator.channel_primary:
        claim_needles = [
            c.title_filter.lower() for c in co_creators_on_channel if c.title_filter is not None
        ]
        return [v for v in videos if not any(needle in v.title.lower() for needle in claim_needles)]

    return list(videos)


def videos_from_source(source: ExtraSource, videos: list[VideoInfo]) -> list[VideoInfo]:
    """The uploads on an extra channel that belong to the creator who lists it."""
    needle = source.title_filter.lower()
    return [v for v in videos if needle in v.title.lower()]


def filter_min_duration(
    videos: list[VideoInfo],
    durations: dict[str, int],
    min_duration_s: int = MIN_DURATION_S,
) -> list[VideoInfo]:
    """Drop videos shorter than `min_duration_s` (YouTube Shorts) from
    `videos`. Pure — takes a pre-fetched `durations` map (video_id ->
    seconds, as returned by `youtube_client.get_video_durations`) rather
    than doing I/O itself, so it's unit-testable without the network.

    A video missing from `durations` (duration lookup failed, or wasn't
    attempted for it) is KEPT, not dropped — this filter only removes
    videos it positively knows are too short; it never treats "unknown"
    as "short".
    """
    return [v for v in videos if durations.get(v.video_id, min_duration_s) >= min_duration_s]


def ingest_one(
    creator: Creator,
    registry: list[Creator],
    source: TranscriptSource = DEFAULT_TRANSCRIPT_SOURCE,
) -> IngestedTranscript | None:
    """List a creator's recent videos, attribute them per the shared-channel
    rule (a no-op for creators with a personal channel), and fetch+save a
    transcript for the most recent attributed one that has an English
    transcript available, falling back through older videos before giving
    up on this creator."""
    assert creator.channel_id is not None
    videos = list_recent_videos(creator.channel_id, max_results=VIDEOS_PER_CHANNEL)
    if not videos:
        print(f"run_ingest: no videos found for {creator.name}", file=sys.stderr)
        return None

    co_creators = [
        c
        for c in registry
        if c.channel_id == creator.channel_id and c.creator_id != creator.creator_id
    ]
    attributed = videos_for_creator(creator, co_creators, videos)
    if not attributed:
        print(
            f"run_ingest: no videos attributed to {creator.name} on its shared channel",
            file=sys.stderr,
        )
        return None

    try:
        durations = get_video_durations([v.video_id for v in attributed])
    except YouTubeApiError as e:
        # A quota blip or transient API failure must not zero out a
        # deadline-morning ingest run. Same fallback the filter itself
        # already applies to any individual video it has no duration
        # for (see `filter_min_duration`'s docstring) — "unknown" is
        # kept, never treated as "too short".
        print(
            f"run_ingest: duration lookup failed ({e}) — skipping the min-duration "
            f"Shorts filter for {creator.name}, proceeding unfiltered",
            file=sys.stderr,
        )
        durations = {}
    selectable = filter_min_duration(attributed, durations)
    if not selectable:
        print(
            f"run_ingest: every video attributed to {creator.name} was under "
            f"{MIN_DURATION_S}s (Shorts) — none selectable",
            file=sys.stderr,
        )
        return None

    for video in selectable:
        transcript = fetch_transcript_from(
            video.video_id, source, duration_seconds=durations.get(video.video_id)
        )
        if transcript is None:
            print(
                f"run_ingest: no transcript for '{video.title}' ({video.video_id}) — "
                f"trying next video for {creator.name}",
                file=sys.stderr,
            )
            continue
        saved_path = save_transcript(transcript)
        return IngestedTranscript(
            creator=creator,
            video=video,
            transcript=transcript,
            saved_path=str(saved_path),
        )

    print(f"run_ingest: no video with a transcript found for {creator.name}", file=sys.stderr)
    return None


def print_summary(results: list[IngestedTranscript]) -> None:
    table = Table(title="Transcript ingestion summary")
    table.add_column("Creator")
    table.add_column("Video title")
    table.add_column("Published")
    table.add_column("Lang")
    table.add_column("Source")
    table.add_column("Segments", justify="right")
    table.add_column("Words", justify="right")
    table.add_column("Saved path")

    for result in results:
        table.add_row(
            result.creator.name,
            result.video.title,
            result.video.published_at.date().isoformat(),
            result.transcript.language,
            "auto" if result.transcript.is_generated else "manual",
            str(len(result.transcript.segments)),
            str(len(result.transcript.full_text.split())),
            result.saved_path,
        )

    console.print(table)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Fetch+save transcripts for a handful of eligible creators (Phase 1 demo)"
    )
    parser.add_argument(
        "--source",
        choices=TRANSCRIPT_SOURCES,
        default=DEFAULT_TRANSCRIPT_SOURCE,
        help=SOURCE_ARG_HELP,
    )
    args = parser.parse_args(argv)

    candidates = eligible_creators(REGISTRY)
    results: list[IngestedTranscript] = []

    for creator in candidates:
        if len(results) >= TARGET_TRANSCRIPT_COUNT:
            break
        result = ingest_one(creator, REGISTRY, args.source)
        if result is not None:
            results.append(result)

    print_summary(results)

    if len(results) < TARGET_TRANSCRIPT_COUNT:
        print(
            f"run_ingest: only saved {len(results)}/{TARGET_TRANSCRIPT_COUNT} transcripts",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

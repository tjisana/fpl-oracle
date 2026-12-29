"""The squads roster creators really hold, public once a deadline passes."""

from __future__ import annotations

import logging

from pydantic import BaseModel, Field

from fpl_oracle.fpl import client
from fpl_oracle.fpl.client import get_current_gameweek
from fpl_oracle.roster.models import Creator

logger = logging.getLogger(__name__)


class CreatorTeam(BaseModel):
    creator_id: str
    gameweek: int = Field(description="the gameweek this squad is from")
    player_ids: list[int]


def held_picks(entry_id: int, gameweek: int) -> client.PicksResponse | None:
    """The picks `entry_id` still holds after `gameweek`. None if not public.

    A Free Hit squad lasts one gameweek, then FPL gives the previous one back.
    """
    picks = client.get_picks(entry_id, gameweek)
    # A loop, because the two halves' Free Hits can fall in consecutive gameweeks.
    while picks is not None and picks.active_chip == "freehit" and gameweek > 1:
        gameweek -= 1
        picks = client.get_picks(entry_id, gameweek)
    return picks


def fetch_creator_teams(creators: list[Creator], gameweek: int | None) -> list[CreatorTeam]:
    """Every creator's squad going into `gameweek` (None means the next one).

    Never reads `gameweek`'s own squads, so re-running a past gameweek gets no
    hindsight. One creator failing costs only that creator."""
    current = get_current_gameweek()
    if current is None:
        return []
    latest = current if gameweek is None else min(current, gameweek - 1)
    if latest < 1:
        return []
    teams: list[CreatorTeam] = []
    for creator in creators:
        if creator.fpl_team_id is None:
            continue
        try:
            held = held_picks(creator.fpl_team_id, latest)
        except Exception as e:  # noqa: BLE001 - one missing team must not cost the rest
            logger.warning("creator_teams: %s skipped: %s", creator.creator_id, e)
            continue
        if held is None:
            logger.warning("creator_teams: %s has no public GW%d team", creator.creator_id, latest)
            continue
        teams.append(
            CreatorTeam(
                creator_id=creator.creator_id,
                gameweek=held.entry_history.event,
                player_ids=[p.element for p in held.picks],
            )
        )
    return teams

"""The creators' template: how much of the roster is on each player.

This is the number the solver and the transfer advice rank by. Two shares are
averaged: creators who OWN the player (their real squads after the last
deadline) and creators who back him in this week's videos, less those selling
or avoiding him. A player his owners are all selling therefore
nets out to about nothing (the two shares can count different creators).

Price is not an input. A backtest of GW1-17 found price-led ranking picked
transfers no better than chance, while creators' squads were the best signal
(PLAN.md, "Half-season review"). Price is only a budget limit, in the solver.

Every creator counts the same. Weighting them by current overall rank was
tried in the same backtest: worse from GW1, within noise from GW5 on.
"""

from __future__ import annotations

from collections import defaultdict

from fpl_oracle.consensus.scoring import PlayerScore, band_of
from fpl_oracle.extract.schemas import PickAction
from fpl_oracle.fpl.creator_teams import CreatorTeam
from fpl_oracle.fpl.players import Player

# Fewer real squads than this is too few to call a template.
MIN_TEAMS = 5


def usable_teams(teams: list[CreatorTeam]) -> list[CreatorTeam]:
    return teams if len(teams) >= MIN_TEAMS else []


def apply_template(
    scores: dict[int, PlayerScore],
    video_creators: set[str],
    teams: list[CreatorTeam],
    players: dict[int, Player],
) -> dict[int, PlayerScore]:
    """`scores` with `template`, `owners` and `supporters` filled in, plus an
    entry for each player creators own but did not mention.

    `video_creators` is everyone whose videos were counted this week, including
    those with nothing to say about a given player. With no usable squads the
    template is the video share alone, and the reverse with no videos.
    """
    teams = usable_teams(teams)
    owners: dict[int, set[str]] = defaultdict(set)
    for team in teams:
        for player_id in team.player_ids:
            if player_id in players:
                owners[player_id].add(team.creator_id)

    out: dict[int, PlayerScore] = {}
    for player_id in sorted(scores.keys() | owners.keys()):
        score = scores.get(player_id) or PlayerScore(
            player_id=player_id,
            band=band_of(players[player_id]),
            weighted_votes=0.0,
            band_score=0.0,
            backers=0,
            detractors=0,
            votes=[],
        )
        # A watchlist mention is interest, not backing. The sign comes from the
        # action, not `value`, which is zero for a creator of zero weight.
        against = {
            v.creator_id
            for v in score.votes
            if v.action in (PickAction.TRANSFER_OUT, PickAction.AVOID)
        }
        backing = {v.creator_id for v in score.votes if v.action is not PickAction.WATCHLIST}
        backing -= against
        owned_by = owners.get(player_id, set())

        shares: list[float] = []
        if teams:
            shares.append(len(owned_by) / len(teams))
        if video_creators:
            shares.append((len(backing) - len(against)) / len(video_creators))
        out[player_id] = score.model_copy(
            update={
                "template": max(0.0, sum(shares) / len(shares)) if shares else 0.0,
                "owners": len(owned_by),
                "supporters": len((owned_by | backing) - against),
            }
        )
    return out

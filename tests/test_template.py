"""The creators' template, and reading the real squads behind it."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from fpl_oracle.consensus.scoring import PlayerScore, score_picks
from fpl_oracle.consensus.template import MIN_TEAMS, apply_template
from fpl_oracle.extract.schemas import PickAction
from fpl_oracle.fpl import creator_teams
from fpl_oracle.fpl.creator_teams import CreatorTeam, fetch_creator_teams
from fpl_oracle.fpl.players import Player, Position
from fpl_oracle.roster.registry import REGISTRY

TEN = [f"c{i}" for i in range(10)]
PLAYERS = {
    pid: Player(
        player_id=pid,
        web_name=f"P{pid}",
        first_name="A",
        second_name=f"P{pid}",
        team_id=pid,
        team_short="T",
        position=Position.MID,
        now_cost=50,
        status="a",
        chance_of_playing_next_round=None,
    )
    for pid in (1, 2, 3)
}


def _teams(owned_by: dict[str, list[int]]) -> list[CreatorTeam]:
    return [CreatorTeam(creator_id=c, gameweek=17, player_ids=owned_by.get(c, [])) for c in TEN]


def _run(
    picks: dict[str, list[tuple[int, PickAction]]], teams: list[CreatorTeam]
) -> dict[int, PlayerScore]:
    full = {c: [(pid, action, 5) for pid, action in ps] for c, ps in picks.items()}
    votes = score_picks(full, dict.fromkeys(TEN, 0.0), PLAYERS)  # weight must not matter
    return apply_template(votes, set(picks), teams, PLAYERS)


def test_averages_owners_and_this_weeks_backers() -> None:
    picks = {"c0": [(1, PickAction.TRANSFER_IN)], "c1": [(2, PickAction.SQUAD_INCLUDE)]}
    score = _run(picks, _teams({c: [1] for c in TEN[:8]}))[1]
    assert score.template == pytest.approx((8 / 10 + 1 / 2) / 2)
    assert score.owners == 8
    assert score.supporters == 8  # c0 both owns and backs him: one supporter


def test_owned_but_being_sold_nets_out() -> None:
    picks = {c: [(1, PickAction.TRANSFER_OUT)] for c in TEN}
    score = _run(picks, _teams({c: [1] for c in TEN}))[1]
    assert score.template == 0
    assert score.supporters == 0


def test_a_player_nobody_mentioned_still_counts_for_his_owners() -> None:
    scores = _run({"c0": [(2, PickAction.CAPTAIN)]}, _teams({c: [1] for c in TEN}))
    assert scores[1].template == pytest.approx(0.5)
    assert scores[1].supporters == 10
    assert scores[1].votes == []


def test_watchlist_is_neither_for_nor_against() -> None:
    score = _run({"c0": [(1, PickAction.WATCHLIST)]}, [])[1]
    assert (score.template, score.supporters) == (0, 0)


def test_videos_stand_alone_when_too_few_teams_were_read() -> None:
    picks = {"c0": [(1, PickAction.SQUAD_INCLUDE)], "c1": [(2, PickAction.SQUAD_INCLUDE)]}
    scores = _run(picks, _teams({c: [3] for c in TEN})[: MIN_TEAMS - 1])
    assert scores[1].template == pytest.approx(0.5)
    assert 3 not in scores


def test_teams_stand_alone_without_videos() -> None:
    assert _run({}, _teams({c: [1] for c in TEN[:5]}))[1].template == pytest.approx(0.5)


def test_owned_players_outside_the_pool_are_ignored() -> None:
    assert _run({}, _teams({c: [999] for c in TEN})) == {}


class TestFetch:
    @pytest.fixture
    def asked(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
        """GW18 is under way; entry 1 played its Free Hit in GW17."""
        calls: list[tuple[int, int]] = []

        def picks(entry_id: int, gameweek: int) -> SimpleNamespace | None:
            calls.append((entry_id, gameweek))
            if entry_id == 2:
                raise RuntimeError("503")
            if entry_id == 3:
                return None
            chip = "freehit" if (entry_id, gameweek) == (1, 17) else None
            return SimpleNamespace(
                active_chip=chip,
                entry_history=SimpleNamespace(event=gameweek),
                picks=[SimpleNamespace(element=entry_id * 100 + gameweek)],
            )

        monkeypatch.setattr(creator_teams, "get_current_gameweek", lambda: 18)
        monkeypatch.setattr(creator_teams.client, "get_picks", picks)
        return calls

    @staticmethod
    def _fetch(entry_ids: list[int | None], gameweek: int | None) -> list[CreatorTeam]:
        creators = [
            REGISTRY[0].model_copy(update={"creator_id": f"c{i}", "fpl_team_id": i})
            for i in entry_ids
        ]
        return fetch_creator_teams(creators, gameweek)

    def test_a_rerun_of_a_past_gameweek_gets_no_hindsight(self, asked) -> None:
        teams = self._fetch([4], 18)
        assert [(t.gameweek, t.player_ids) for t in teams] == [(17, [417])]
        assert all(gw < 18 for _, gw in asked)

    def test_the_next_gameweek_reads_the_latest_squads(self, asked) -> None:
        assert self._fetch([4], 19)[0].gameweek == 18
        assert self._fetch([4], None)[0].gameweek == 18

    def test_a_free_hit_squad_is_swapped_for_the_one_underneath(self, asked) -> None:
        assert self._fetch([1], 18)[0].player_ids == [116]

    def test_one_failure_costs_only_that_creator(self, asked) -> None:
        assert [t.creator_id for t in self._fetch([2, 3, None, 4], 19)] == ["c4"]

    def test_no_squads_before_gameweek_two(self, asked) -> None:
        assert self._fetch([4], 1) == []

"""Transfer recommender tests.

The recommender's job is to be HONEST more than clever: it must refuse to
price a -4 in units it doesn't have, refuse to assert affordability it
can't prove, and treat "roll" as a real answer. These pin exactly that.
"""

from __future__ import annotations

from typing import ClassVar

import pytest

from fpl_oracle.consensus.scoring import PlayerScore
from fpl_oracle.fpl.availability import Availability, AvailabilityVerdict
from fpl_oracle.fpl.players import Player, Position
from fpl_oracle.fpl.selling import (
    DerivedPrice,
    SquadPricing,
    season_start_price,
    selling_price,
)
from fpl_oracle.solver.squad import BENCH_WEIGHT
from fpl_oracle.solver.transfers import (
    MIN_BACKERS_TO_RECOMMEND,
    Affordability,
    TransferRecommendation,
    Verdict,
    build_moves,
    recommend_transfer,
)


def _player(pid: int, name: str, pos: Position, cost: int, team: int = 1) -> Player:
    return Player(
        player_id=pid,
        web_name=name,
        first_name=name,
        second_name=name,
        team_id=team,
        team_short=f"T{team}",
        position=pos,
        now_cost=cost,
        status="a",
        chance_of_playing_next_round=None,
    )


def _score(pid: int, band_score: float, backers: int = 0, detractors: int = 0) -> PlayerScore:
    return PlayerScore(
        player_id=pid,
        band="MID-5",
        weighted_votes=backers * 1.0,
        band_score=band_score,
        backers=backers,
        detractors=detractors,
        votes=[],
        template=band_score,
        supporters=backers,
    )


def _pricing(owned: list[Player], bank: int = 0, verified: bool = True) -> SquadPricing:
    return SquadPricing(
        prices={
            p.player_id: DerivedPrice(
                player_id=p.player_id,
                purchase_price=p.now_cost,
                now_cost=p.now_cost,
                selling_price=p.now_cost,
                source="season-start",
            )
            for p in owned
        },
        bank=bank,
        verified=verified,
        note="test",
    )


def _excluded(pid: int) -> AvailabilityVerdict:
    return AvailabilityVerdict(
        player_id=pid,
        availability=Availability.EXCLUDED,
        multiplier=0.0,
        reason="injured",
        status="i",
        chance_of_playing_next_round=0,
    )


class TestSellingPriceRule:
    """FPL shares a rise at half, rounded DOWN, and bears a fall in full.
    Getting this wrong overstates budget on every risen player."""

    def test_a_one_tenth_rise_returns_nothing(self) -> None:
        # 1 // 2 == 0 — the case that makes a naive now_cost reading wrong
        # even in the opening week of a season.
        assert selling_price(75, 76) == 75

    def test_a_two_tenth_rise_is_shared(self) -> None:
        assert selling_price(75, 77) == 76

    def test_a_fall_is_borne_in_full(self) -> None:
        assert selling_price(75, 70) == 70

    def test_no_change_sells_at_cost(self) -> None:
        assert selling_price(75, 75) == 75

    def test_season_start_price_backs_out_the_drift(self) -> None:
        assert season_start_price(now_cost=76, cost_change_start=1) == 75


class TestReconciliation:
    def test_verified_when_totals_agree(self) -> None:
        """Reconciliation runs against MARKET value (now_cost, here 76
        with no rollback requested), not the derived selling total (75,
        because a 1-tenth rise shares nothing). This is the fixed
        contract from the GW2 bug: a reported value of 75 (matching
        selling) must NOT verify, only 76 (matching market value) does —
        see TestMarketValueReconciliation for the full regression."""
        from fpl_oracle.fpl.selling import derive_squad_pricing

        result = derive_squad_pricing(
            owned_player_ids=[1],
            elements_by_id={1: {"now_cost": 76, "cost_change_start": 1}},
            purchase_from_transfers={},
            bank=0,
            reported_squad_value=76,
        )
        assert result.verified is True
        assert result.prices[1].selling_price == 75
        assert result.market_value_at_deadline == 76

    def test_unverified_when_totals_disagree(self) -> None:
        from fpl_oracle.fpl.selling import derive_squad_pricing

        result = derive_squad_pricing(
            owned_player_ids=[1],
            elements_by_id={1: {"now_cost": 76, "cost_change_start": 1}},
            purchase_from_transfers={},
            bank=0,
            reported_squad_value=900,
        )
        assert result.verified is False
        assert "UNVERIFIED" in result.note

    def test_transfer_log_price_beats_season_start(self) -> None:
        from fpl_oracle.fpl.selling import derive_squad_pricing

        result = derive_squad_pricing(
            owned_player_ids=[1],
            elements_by_id={1: {"now_cost": 80, "cost_change_start": 5}},
            purchase_from_transfers={1: 78},
            bank=0,
            reported_squad_value=None,
        )
        assert result.prices[1].purchase_price == 78
        assert result.prices[1].source == "transfer-log"


class TestMarketValueReconciliation:
    """The GW2 bug: FPL's reported `entry_history.value` is squad MARKET
    value at the gameweek's deadline (sum(now_cost at the deadline) +
    bank) — NOT the derived selling total. `cost_change_event` only
    recovers deadline prices when the squad being checked is for
    bootstrap's CURRENT event, since it's defined as "change since the
    current event's deadline".

    Live proof: owner's GW2 squad (entry 6460595), reported value 1001,
    bank 5. Selling total is 995 (995 + 5 == 1000 != 1001) — correct
    anyway, because selling price is not what gets reconciled. now_cost
    today sums to 996, because one owned player rose +1 and another fell
    -1 AFTER the GW2 deadline and those moves cancel; rolling both back
    by `cost_change_event` also gives 996, so 996 + 5 == 1001 matches
    too — but that cancellation also means summing with `+` instead of
    `-` in the rollback would give the exact same total, so a second
    fixture below (`test_rollback_sign_is_pinned...`) breaks the
    cancellation to pin the subtraction's sign.

    The fixture below has three named players and 12 untouched fillers:

    * id 368 — bought via the transfer log at 70, no price move at all
      (purchase == now_cost, so it never participates in either the rise
      or the fall being tested).
    * THE RISER — an initial-squad player who rose £0.2m since the
      season started (`cost_change_start=2`, so `purchase = now_cost -
      2`) and a further £0.1m after the GW2 deadline
      (`cost_change_event=1`). Selling shares half the total rise,
      rounded down: `selling = purchase + 1`.
    * THE FALLER (id 14) — an initial-squad player who fell £0.1m since
      the season started (`cost_change_start=-1`, so `purchase = now_cost
      + 1`) and, in the main regression, a further £0.1m after the GW2
      deadline (`cost_change_event=-1`). A fall is borne in full, so
      `selling = now_cost` regardless of `cost_change_event`.
    """

    FILLER_IDS: ClassVar[list[int]] = list(range(1, 13))
    FILLER_NOW_COST = 70
    RISER_ID = 233
    FALLER_ID = 14
    TRANSFER_LOG_ID = 368
    OWNED_IDS: ClassVar[list[int]] = [TRANSFER_LOG_ID, RISER_ID, FALLER_ID, *FILLER_IDS]
    PURCHASE_FROM_TRANSFERS: ClassVar[dict[int, int]] = {TRANSFER_LOG_ID: 70}

    def _elements(self, *, faller_now_cost: int, faller_cost_change_event: int) -> dict[int, dict]:
        elements = {
            pid: {
                "now_cost": self.FILLER_NOW_COST,
                "cost_change_start": 0,
                "cost_change_event": 0,
            }
            for pid in self.FILLER_IDS
        }
        elements[self.TRANSFER_LOG_ID] = {
            "now_cost": 70,
            "cost_change_start": 0,
            "cost_change_event": 0,
        }
        elements[self.RISER_ID] = {
            "now_cost": 71,
            "cost_change_start": 2,
            "cost_change_event": 1,
        }
        elements[self.FALLER_ID] = {
            "now_cost": faller_now_cost,
            "cost_change_start": -1,
            "cost_change_event": faller_cost_change_event,
        }
        return elements

    def test_gw2_regression_market_value_reconciles_after_rollback(self) -> None:
        from fpl_oracle.fpl.selling import derive_squad_pricing

        elements = self._elements(faller_now_cost=15, faller_cost_change_event=-1)

        result = derive_squad_pricing(
            owned_player_ids=self.OWNED_IDS,
            elements_by_id=elements,
            purchase_from_transfers=self.PURCHASE_FROM_TRANSFERS,
            bank=5,
            reported_squad_value=1001,
            squad_gameweek=2,
            current_event=2,
        )

        assert sum(p.selling_price for p in result.prices.values()) == 995
        assert result.adjusted_for_event_changes is True
        assert result.market_value_at_deadline == 996
        assert result.verified is True

    def test_rollback_sign_is_pinned_by_a_squad_whose_moves_do_not_cancel(self) -> None:
        """The regression above has the riser's +1 and the faller's -1
        cancel in aggregate, so summing `now_cost + cost_change_event`
        instead of `now_cost - cost_change_event` would produce the exact
        same total and this suite would stay green with the sign wrong.
        Here only the riser moves after the deadline (the faller's
        `cost_change_event` is 0), so the two conventions diverge: the
        correct rollback gives 995 (verifies against 1000 + bank 5);
        the wrong one gives 997 (would not). Confirmed by hand: flipping
        the `-` to `+` in `derive_squad_pricing` makes this test fail."""
        from fpl_oracle.fpl.selling import derive_squad_pricing

        elements = self._elements(faller_now_cost=15, faller_cost_change_event=0)

        result = derive_squad_pricing(
            owned_player_ids=self.OWNED_IDS,
            elements_by_id=elements,
            purchase_from_transfers=self.PURCHASE_FROM_TRANSFERS,
            bank=5,
            reported_squad_value=1000,
            squad_gameweek=2,
            current_event=2,
        )

        assert result.adjusted_for_event_changes is True
        assert result.market_value_at_deadline == 995
        assert result.verified is True

    def test_not_the_current_event_but_now_costs_happen_to_match(self) -> None:
        from fpl_oracle.fpl.selling import derive_squad_pricing

        elements = self._elements(faller_now_cost=15, faller_cost_change_event=-1)

        result = derive_squad_pricing(
            owned_player_ids=self.OWNED_IDS,
            elements_by_id=elements,
            purchase_from_transfers=self.PURCHASE_FROM_TRANSFERS,
            bank=5,
            reported_squad_value=1001,
            squad_gameweek=2,
            current_event=3,
        )

        # now_cost alone (no rollback, since squad_gameweek != current_event)
        # sums to the same 996 here, so it still verifies — but NOT
        # because a rollback happened, and the note must not claim a
        # deadline it never rolled back to.
        assert result.adjusted_for_event_changes is False
        assert result.market_value_at_deadline == 996
        assert result.verified is True
        assert "not rolled back to a deadline" in result.note

    def test_unadjusted_mismatch_when_post_deadline_moves_do_not_cancel(self) -> None:
        from fpl_oracle.fpl.selling import derive_squad_pricing

        # The faller's post-deadline fall is dropped: now_cost stayed at
        # its GW2 deadline price of 16, so the now_cost sum no longer
        # happens to match, and current_event != squad_gameweek means it
        # can't be rolled back either.
        elements = self._elements(faller_now_cost=16, faller_cost_change_event=0)

        result = derive_squad_pricing(
            owned_player_ids=self.OWNED_IDS,
            elements_by_id=elements,
            purchase_from_transfers=self.PURCHASE_FROM_TRANSFERS,
            bank=5,
            reported_squad_value=1001,
            squad_gameweek=2,
            current_event=3,
        )

        assert result.verified is False
        assert "could not be rolled back" in result.note
        assert "GW2" in result.note
        assert "GW3" in result.note

    def test_mid_season_entrant_unverified_even_when_totals_match(self) -> None:
        from fpl_oracle.fpl.selling import derive_squad_pricing

        result = derive_squad_pricing(
            owned_player_ids=[1],
            elements_by_id={1: {"now_cost": 76, "cost_change_start": 1, "cost_change_event": 0}},
            purchase_from_transfers={},
            bank=0,
            reported_squad_value=76,
            squad_gameweek=5,
            current_event=5,
            started_event=5,
        )

        assert result.verified is False
        assert "UNVERIFIED" in result.note
        assert "GW5" in result.note


class TestLegality:
    def test_cannot_swap_across_positions(self) -> None:
        owned = [_player(1, "Keeper", Position.GK, 45)]
        pool = [_player(2, "Striker", Position.FWD, 45)]
        moves = build_moves(owned=owned, pool=pool, scores={}, verdicts={}, pricing=_pricing(owned))
        assert moves == []

    def test_club_limit_is_enforced_after_the_swap(self) -> None:
        owned = [_player(i, f"P{i}", Position.MID, 50, team=9) for i in range(1, 4)]
        owned.append(_player(4, "Other", Position.MID, 50, team=2))
        # A fourth player from club 9 would break the 3-per-club rule.
        pool = [_player(5, "Fourth", Position.MID, 50, team=9)]
        moves = build_moves(owned=owned, pool=pool, scores={}, verdicts={}, pricing=_pricing(owned))
        assert all(m.out_player_id != 4 for m in moves), "swapping in a 4th from club 9 is illegal"

    def test_swapping_within_the_same_club_is_always_legal(self) -> None:
        owned = [_player(i, f"P{i}", Position.MID, 50, team=9) for i in range(1, 4)]
        pool = [_player(5, "Same", Position.MID, 50, team=9)]
        moves = build_moves(owned=owned, pool=pool, scores={}, verdicts={}, pricing=_pricing(owned))
        assert moves, "the outgoing player frees the slot, so the count is unchanged"

    def test_unaffordable_moves_are_dropped(self) -> None:
        owned = [_player(1, "Cheap", Position.MID, 45)]
        pool = [_player(2, "Dear", Position.MID, 120)]
        moves = build_moves(
            owned=owned, pool=pool, scores={}, verdicts={}, pricing=_pricing(owned, bank=0)
        )
        assert moves == []

    def test_bank_extends_the_budget(self) -> None:
        owned = [_player(1, "Cheap", Position.MID, 45)]
        pool = [_player(2, "Dear", Position.MID, 60)]
        moves = build_moves(
            owned=owned, pool=pool, scores={}, verdicts={}, pricing=_pricing(owned, bank=15)
        )
        assert len(moves) == 1

    def test_an_excluded_player_is_never_a_transfer_target(self) -> None:
        owned = [_player(1, "Mine", Position.MID, 50)]
        pool = [_player(2, "Injured", Position.MID, 50)]
        moves = build_moves(
            owned=owned,
            pool=pool,
            scores={},
            verdicts={2: _excluded(2)},
            pricing=_pricing(owned),
        )
        assert moves == []


class TestAffordabilityHonesty:
    def test_unverified_pricing_flags_rather_than_asserts(self) -> None:
        """With £0 in the bank a wrong selling price is the difference
        between a legal transfer and one the owner cannot make. Unproven
        affordability must be stated, not assumed away."""
        owned = [_player(1, "Mine", Position.MID, 50)]
        pool = [_player(2, "Theirs", Position.MID, 50)]
        moves = build_moves(
            owned=owned,
            pool=pool,
            scores={},
            verdicts={},
            pricing=_pricing(owned, verified=False),
        )
        assert moves[0].affordability is Affordability.UNVERIFIED
        assert any("unverified" in n for n in moves[0].notes)

    def test_verified_pricing_states_affordability(self) -> None:
        owned = [_player(1, "Mine", Position.MID, 50)]
        pool = [_player(2, "Theirs", Position.MID, 50)]
        moves = build_moves(owned=owned, pool=pool, scores={}, verdicts={}, pricing=_pricing(owned))
        assert moves[0].affordability is Affordability.AFFORDABLE


class TestVerdicts:
    def test_an_unavailable_player_forces_a_move(self) -> None:
        owned = [_player(1, "Injured", Position.MID, 50), _player(2, "Fine", Position.MID, 50)]
        pool = [_player(3, "Replacement", Position.MID, 50)]
        rec = recommend_transfer(
            owned=owned,
            pool=pool,
            scores={3: _score(3, 0.9, backers=4)},
            verdicts={1: _excluded(1)},
            pricing=_pricing(owned),
            free_transfers=1,
            gameweek=2,
        )
        assert rec.verdict is Verdict.FORCED_MOVE
        assert rec.recommended is not None
        assert rec.recommended.out_name == "Injured"
        assert rec.unavailable_owned == ["Injured"]

    def test_a_thinly_backed_move_does_not_spend_the_transfer(self) -> None:
        """Consensus here is sparse — one enthusiastic creator is noise."""
        owned = [_player(1, "Mine", Position.MID, 50)]
        pool = [_player(2, "Hyped", Position.MID, 50)]
        rec = recommend_transfer(
            owned=owned,
            pool=pool,
            scores={2: _score(2, 1.0, backers=MIN_BACKERS_TO_RECOMMEND - 1)},
            verdicts={},
            pricing=_pricing(owned),
            free_transfers=1,
        )
        assert rec.verdict is Verdict.ROLL

    def test_a_well_backed_clear_upgrade_uses_the_transfer(self) -> None:
        owned = [_player(1, "Mine", Position.MID, 50)]
        pool = [_player(2, "Better", Position.MID, 50)]
        rec = recommend_transfer(
            owned=owned,
            pool=pool,
            scores={1: _score(1, 0.0), 2: _score(2, 0.9, backers=5)},
            verdicts={},
            pricing=_pricing(owned),
            free_transfers=1,
        )
        assert rec.verdict is Verdict.USE_FREE_TRANSFER
        assert rec.recommended is not None
        assert rec.recommended.in_name == "Better"

    def test_roll_is_fully_populated_not_empty(self) -> None:
        """A roll is an answer, not a failure — it must still carry the
        shortlist that was considered and rejected."""
        owned = [_player(1, "Mine", Position.MID, 50)]
        pool = [_player(2, "Meh", Position.MID, 50)]
        rec = recommend_transfer(
            owned=owned,
            pool=pool,
            scores={2: _score(2, 0.5, backers=1)},
            verdicts={},
            pricing=_pricing(owned),
            free_transfers=1,
        )
        assert rec.verdict is Verdict.ROLL
        assert rec.shortlist, "a roll must still show what it looked at"
        assert rec.reasoning
        assert "next gameweek" in rec.reasoning

    def test_no_legal_move_is_reported_distinctly(self) -> None:
        owned = [_player(1, "Mine", Position.MID, 50)]
        rec = recommend_transfer(
            owned=owned,
            pool=[],
            scores={},
            verdicts={},
            pricing=_pricing(owned),
            free_transfers=1,
        )
        assert rec.verdict is Verdict.NO_LEGAL_MOVE
        assert "extraction" in rec.reasoning

    def test_undetermined_free_transfers_assume_the_guaranteed_minimum(self) -> None:
        owned = [_player(1, "Mine", Position.MID, 50)]
        pool = [_player(2, "Other", Position.MID, 50)]
        rec = recommend_transfer(
            owned=owned,
            pool=pool,
            scores={},
            verdicts={},
            pricing=_pricing(owned),
            free_transfers=None,
        )
        assert rec.free_transfers == 1
        assert "assuming 1" in rec.reasoning


class TestShortlistIsInformative:
    def test_shortlist_shows_one_row_per_outgoing_player(self) -> None:
        """An unavailable player's depressed coefficient makes every swap
        involving them outrank everything else, so a raw ranking becomes
        five ways to replace one person."""
        owned = [_player(1, "Weak", Position.MID, 50), _player(2, "Fine", Position.MID, 50)]
        pool = [_player(i, f"Cand{i}", Position.MID, 50) for i in range(3, 8)]
        rec = recommend_transfer(
            owned=owned,
            pool=pool,
            scores={
                1: _score(1, 0.0),
                2: _score(2, 0.4),
                **{i: _score(i, 0.9) for i in range(3, 8)},
            },
            verdicts={},
            pricing=_pricing(owned),
            free_transfers=1,
        )
        outgoing = [m.out_player_id for m in rec.shortlist]
        assert len(outgoing) == len(set(outgoing)), "one row per outgoing player"


class TestNeverPricesAHit:
    def test_a_strongly_backed_move_is_surfaced_never_endorsed_as_a_hit(self) -> None:
        """Band scores have no points unit, so the system must not claim a
        gain is 'worth -4'. It shows the move and leaves the call to a human."""
        owned = [_player(1, "Mine", Position.MID, 50)]
        pool = [_player(2, "Great", Position.MID, 50)]
        rec = recommend_transfer(
            owned=owned,
            pool=pool,
            scores={1: _score(1, 0.49), 2: _score(2, 0.5, backers=5)},
            verdicts={},
            pricing=_pricing(owned),
            free_transfers=1,
        )
        # marginal gain, well backed -> rolled, but kept visible
        assert rec.verdict is Verdict.ROLL
        assert rec.worth_considering
        assert rec.worth_considering[0].in_name == "Great"


class TestBenchedUnavailableDoesNotForceAMove:
    """Found on the real GW2 run. Chiesa was injured on the BENCH, and the
    recommender called it a FORCED_MOVE — proposing to spend the only free
    transfer on a player whose absence costs autosub cover and nothing
    else, while a 1-backer starter sat next to a 5-backer replacement.

    An unavailable player only forces a transfer when they are in the XI,
    because that is when the squad cannot field 11 who will play."""

    def test_benched_unavailable_player_does_not_force(self) -> None:
        owned = [
            _player(1, "BenchInjured", Position.MID, 50),
            _player(2, "Starter", Position.MID, 50),
        ]
        pool = [_player(3, "Sub", Position.MID, 50)]
        rec = recommend_transfer(
            owned=owned,
            pool=pool,
            scores={3: _score(3, 0.9, backers=4)},
            verdicts={1: _excluded(1)},
            pricing=_pricing(owned),
            free_transfers=1,
            starting_player_ids={2},  # player 1 is on the bench
        )
        assert rec.verdict is not Verdict.FORCED_MOVE

    def test_the_benched_case_is_explained_not_hidden(self) -> None:
        owned = [
            _player(1, "BenchInjured", Position.MID, 50),
            _player(2, "Starter", Position.MID, 50),
        ]
        pool = [_player(3, "Sub", Position.MID, 50)]
        rec = recommend_transfer(
            owned=owned,
            pool=pool,
            scores={3: _score(3, 0.5, backers=1)},
            verdicts={1: _excluded(1)},
            pricing=_pricing(owned),
            free_transfers=1,
            starting_player_ids={2},
        )
        assert "BENCHED" in rec.reasoning
        assert "BenchInjured" in rec.unavailable_owned

    def test_an_unavailable_STARTER_still_forces(self) -> None:
        owned = [
            _player(1, "StarterInjured", Position.MID, 50),
            _player(2, "Fine", Position.MID, 50),
        ]
        pool = [_player(3, "Sub", Position.MID, 50)]
        rec = recommend_transfer(
            owned=owned,
            pool=pool,
            scores={3: _score(3, 0.9, backers=4)},
            verdicts={1: _excluded(1)},
            pricing=_pricing(owned),
            free_transfers=1,
            starting_player_ids={1, 2},
        )
        assert rec.verdict is Verdict.FORCED_MOVE
        assert rec.recommended is not None
        assert rec.recommended.out_name == "StarterInjured"

    def test_absent_xi_information_is_conservative(self) -> None:
        """With no XI data, assume everyone starts — that can only make an
        exclusion look more urgent, never less."""
        owned = [_player(1, "Injured", Position.MID, 50)]
        pool = [_player(2, "Sub", Position.MID, 50)]
        rec = recommend_transfer(
            owned=owned,
            pool=pool,
            scores={2: _score(2, 0.9, backers=4)},
            verdicts={1: _excluded(1)},
            pricing=_pricing(owned),
            free_transfers=1,
        )
        assert rec.verdict is Verdict.FORCED_MOVE


def _team() -> list[Player]:
    """A full, legal squad: GK 1-2, DEF 11-15, MID 21-25, FWD 31-33."""
    ids = {
        Position.GK: [1, 2],
        Position.DEF: [11, 12, 13, 14, 15],
        Position.MID: [21, 22, 23, 24, 25],
        Position.FWD: [31, 32, 33],
    }
    return [_player(i, f"P{i}", pos, 50, team=i) for pos, group in ids.items() for i in group]


def _recommend(
    scores: dict[int, PlayerScore],
    pool: list[Player],
    *,
    bank: int = 0,
    free_transfers: int = 1,
    starting: set[int] | None = None,
    unavailable: tuple[int, ...] = (),
    prices: dict[int, int] | None = None,
) -> TransferRecommendation:
    """Against a full squad whose players all sit at half the creators."""
    owned = [
        p.model_copy(update={"now_cost": (prices or {}).get(p.player_id, 50)}) for p in _team()
    ]
    return recommend_transfer(
        owned=owned,
        pool=pool,
        scores={p.player_id: _score(p.player_id, 0.5, backers=9) for p in owned} | scores,
        verdicts={pid: _excluded(pid) for pid in unavailable},
        pricing=_pricing(owned, bank=bank),
        free_transfers=free_transfers,
        starting_player_ids=starting,
    )


class TestTemplateFirst:
    GAPS: ClassVar = {90: _score(90, 1.0, backers=19), 91: _score(91, 0.8, backers=15)}

    @staticmethod
    def _pool(cost: int = 50) -> list[Player]:
        return [
            _player(90, "Big", Position.MID, cost, team=90),
            _player(91, "Small", Position.DEF, cost, team=91),
        ]

    def test_price_does_not_rank_moves(self) -> None:
        rec = _recommend(
            {90: _score(90, 0.7, backers=12), 91: _score(91, 0.9, backers=17)},
            [
                _player(90, "Dear", Position.MID, 120, team=90),
                _player(91, "Cheap", Position.MID, 45, team=91),
            ],
            bank=200,
        )
        assert rec.recommended is not None and rec.recommended.in_name == "Cheap"

    def test_a_new_starter_counts_in_full_even_when_he_replaces_a_bench_player(self) -> None:
        """P15 is benched on 0. Swapping him for a 0.9 defender puts that
        defender in the XI and a 0.5 player on the bench."""
        rec = _recommend(
            {15: _score(15, 0.0), 90: _score(90, 0.9, backers=17)},
            [_player(90, "New", Position.DEF, 50, team=90)],
            starting={p.player_id for p in _team()} - {2, 14, 15, 33},
        )
        assert rec.recommended is not None and rec.recommended.out_name == "P15"
        assert rec.recommended.delta == pytest.approx((0.9 - 0.5) + BENCH_WEIGHT * 0.5)

    def test_a_player_creators_own_but_did_not_mention_can_be_recommended(self) -> None:
        quiet = _score(90, 0.9).model_copy(update={"supporters": 8})
        rec = _recommend({90: quiet}, [_player(90, "Quiet", Position.MID, 50, team=90)])
        assert rec.verdict is Verdict.USE_FREE_TRANSFER

    def test_a_thin_favourite_does_not_hide_a_well_backed_move(self) -> None:
        rec = _recommend(
            {90: _score(90, 1.0, backers=1), 91: _score(91, 0.9, backers=17)},
            [
                _player(90, "Thin", Position.MID, 50, team=90),
                _player(91, "Backed", Position.MID, 50, team=91),
            ],
        )
        assert rec.recommended is not None and rec.recommended.in_name == "Backed"

    def test_one_free_transfer_plans_one_move(self) -> None:
        rec = _recommend(self.GAPS, self._pool(), free_transfers=1)
        assert rec.recommended is not None and rec.recommended.in_name == "Big"
        assert rec.follow_ups == []

    def test_spare_free_transfers_go_to_the_next_biggest_gap_then_stop(self) -> None:
        rec = _recommend(self.GAPS, self._pool(), free_transfers=5)
        # Only two gaps clear the bar, so three transfers stay banked.
        assert [m.in_name for m in rec.follow_ups] == ["Small"]
        assert "Small" in rec.reasoning

    def test_follow_ups_spend_only_the_money_left(self) -> None:
        """£1.0m in the bank buys either £6.0m player, not both."""
        rec = _recommend(self.GAPS, self._pool(cost=60), free_transfers=2, bank=10)
        assert rec.recommended is not None and rec.recommended.in_name == "Big"
        assert rec.follow_ups == []

    def test_follow_ups_keep_to_three_per_club(self) -> None:
        pool = [p.model_copy(update={"team_id": 7}) for p in self._pool()]
        scores = self.GAPS | {i: _score(i, 0.9, backers=17) for i in (11, 12)}
        owned = [p.model_copy(update={"team_id": 7}) if p.player_id < 13 else p for p in _team()]
        owned = [
            p.model_copy(update={"team_id": p.player_id}) if p.player_id < 3 else p for p in owned
        ]
        rec = recommend_transfer(
            owned=owned,
            pool=pool,
            scores={p.player_id: _score(p.player_id, 0.5, backers=9) for p in owned} | scores,
            verdicts={},
            pricing=_pricing(owned),
            free_transfers=2,
        )
        assert rec.recommended is not None and rec.recommended.in_name == "Big"
        assert rec.follow_ups == []

    def test_every_unavailable_starter_is_fixed_before_other_gaps(self) -> None:
        """Two holes, two transfers: the second goes to the forward, though his
        only replacement is thinly backed, and not to the bigger template gap."""
        rec = _recommend(
            self.GAPS | {92: _score(92, 0.1, backers=2)},
            [*self._pool(), _player(92, "Sub", Position.FWD, 50, team=92)],
            free_transfers=2,
            unavailable=(21, 31),
        )
        assert rec.verdict is Verdict.FORCED_MOVE
        moves = [rec.recommended, *rec.follow_ups]
        assert {m.out_name for m in moves if m} == {"P21", "P31"}

    def test_a_benched_unavailable_player_is_not_forced_in_a_follow_up(self) -> None:
        rec = _recommend(
            self.GAPS | {92: _score(92, 0.9, backers=17)},
            [*self._pool(), _player(92, "Keeper", Position.GK, 50, team=92)],
            free_transfers=5,
            unavailable=(2,),
            starting={p.player_id for p in _team()} - {2, 15, 25, 33},
        )
        assert rec.follow_ups
        assert not any(m.forced for m in rec.follow_ups)

    def test_no_hit_is_offered_while_a_free_transfer_is_left(self) -> None:
        spare = _recommend(self.GAPS, self._pool(), free_transfers=5, unavailable=(21,))
        assert spare.verdict is Verdict.FORCED_MOVE
        assert [m.in_name for m in spare.follow_ups] == ["Small"]
        assert spare.hit_candidates == []
        used_up = _recommend(self.GAPS, self._pool(), free_transfers=1, unavailable=(21,))
        assert {m.in_name for m in used_up.hit_candidates} == {"Small"}

    def test_the_plan_never_buys_back_a_player_it_sold(self) -> None:
        """P12 -> Y is what is wanted, but only affordable after P21 is sold, so
        P11 goes first. Buying P11 back would waste a third transfer."""
        rec = _recommend(
            {
                **{i: _score(i, 0.3, backers=5) for i in (24, 25, 32, 33)},
                11: _score(11, 0.4, backers=8),
                12: _score(12, 0.0),
                90: _score(90, 0.9, backers=17),
                91: _score(91, 0.9, backers=17),
            },
            [
                _player(90, "Y", Position.DEF, 60, team=90),
                _player(91, "W", Position.MID, 50, team=91),
                _player(11, "P11", Position.DEF, 60, team=11),
            ],
            free_transfers=3,
            prices={11: 60, 12: 40, 21: 100, 22: 40, 23: 40, 24: 40, 25: 40},
        )
        moves = [m for m in [rec.recommended, *rec.follow_ups] if m]
        assert moves[0].out_name == "P11"
        assert not {m.in_name for m in moves} & {m.out_name for m in moves}

    def test_a_roll_at_the_maximum_says_nothing_more_is_banked(self) -> None:
        rec = _recommend({}, [_player(90, "Meh", Position.MID, 50, team=90)], free_transfers=5)
        assert rec.verdict is Verdict.ROLL
        assert "already hold the maximum" in rec.reasoning

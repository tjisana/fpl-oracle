"""In-season transfer recommender: given the squad the owner ALREADY has,
is any single change worth making?

WHY THIS ISN'T `build_squad`. `solver/squad.py` answers a cold-start
question — "pick 15 from £100m" — which is asked once a season. It is
still the right tool for a wildcard or free hit. In-season the question
inverts: the owner holds 15 players and (usually) one free transfer, and
a fresh optimal 15 is unusable advice because it implies ten transfers
they cannot make.

WHY ENUMERATION AND NOT AN ILP. The real decision space with one free
transfer is small enough to enumerate exactly — 15 owned x the
same-position candidates, a few hundred evaluations. An ILP would buy no
extra search power here, and it would cost two things: its objective is a
squad-CONSTRUCTION prior whose price term rewards churning toward
expensive players, and a solver that proposes an N-transfer plan
implicitly claims it can price N x (-4), which nothing in this system
can. Enumeration also carries the explanation for free: every move keeps
the votes behind it.

WHY MOVES ARE RANKED BY SQUAD VALUE. The aim is to close the gap to the
creators' template one transfer at a time, biggest gap first. A move is worth
what it adds to the whole squad (`solver.squad.squad_value`: best XI in full,
bench at a tenth), so a template player who would start counts in full even
when the player making way was on the bench. Price only decides what is
affordable.

WHAT THIS DELIBERATELY WILL NOT DO. It will not recommend taking a -4 on
consensus strength. Shares of creators have no points unit, so any threshold
claiming "this gain is worth 4 points" would be a fabricated conversion
wearing a constant's clothing. Hits are recommended ONLY when forced by
facts — an unavailable player the squad cannot cover. Moves that would
need a hit but carry real backing are SURFACED for the owner to judge,
with the evidence attached, and never endorsed by the system.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, Field

from fpl_oracle.consensus.scoring import PlayerScore
from fpl_oracle.fpl.availability import Availability, AvailabilityVerdict
from fpl_oracle.fpl.players import Player, Position
from fpl_oracle.fpl.selling import DerivedPrice, SquadPricing
from fpl_oracle.solver.squad import coefficient, squad_value

MAX_PER_CLUB = 3
MAX_FREE_TRANSFERS = 5

# How many alternatives to keep per outgoing player before ranking, and
# how many moves to show. Enumeration is cheap; the cap is about a report
# a human will actually read.
SHORTLIST_SIZE = 5

# Minimum distinct creators owning or backing an incoming player before a move
# can be RECOMMENDED (as opposed to merely listed). One or two enthusiastic
# voices are noise, not a template.
MIN_BACKERS_TO_RECOMMEND = 3

# Squad value a move must add before it is worth a free transfer: about a tenth
# of the creators, for a starter. The bar the GW1-17 backtest used; it was not
# tuned, and each run records what it judged so that it can be.
MIN_DELTA_TO_RECOMMEND = 0.1


class Verdict(StrEnum):
    ROLL = "ROLL"
    USE_FREE_TRANSFER = "USE_FREE_TRANSFER"
    FORCED_MOVE = "FORCED_MOVE"
    NO_LEGAL_MOVE = "NO_LEGAL_MOVE"


class Affordability(StrEnum):
    AFFORDABLE = "AFFORDABLE"
    TOO_EXPENSIVE = "TOO_EXPENSIVE"
    UNVERIFIED = "UNVERIFIED"


class CandidateMove(BaseModel):
    """One single-transfer swap, with every input to the decision kept."""

    out_player_id: int
    out_name: str
    in_player_id: int
    in_name: str
    position: Position

    delta: float = Field(description="squad value the move adds; the ranking key")
    price_delta_m: float
    consensus_delta: float = Field(description="template(in) - template(out)")

    in_backers: int = Field(description="creators owning or backing him (`supporters`)")
    in_detractors: int
    out_backers: int
    out_detractors: int

    affordability: Affordability
    budget_m: float | None = Field(
        description="selling price of the outgoing player plus bank; None if underivable"
    )
    out_availability: Availability
    in_availability: Availability
    out_is_starting: bool = Field(
        default=True, description="the outgoing player was in the starting XI, not on the bench"
    )
    forced: bool = Field(
        default=False,
        description=(
            "the outgoing player is EXCLUDED *and* was starting — this move fixes a real "
            "hole in the XI. An EXCLUDED player on the BENCH is not forced: they cost "
            "nothing but autosub cover, and spending the free transfer there instead of on "
            "a genuine upgrade is usually the worse move."
        ),
    )
    notes: list[str] = Field(default_factory=list)


class DeltaDistribution(BaseModel):
    """Summary of the squad-value deltas this run judged.

    MIN_DELTA_TO_RECOMMEND is an uncalibrated guess (see its comment), and
    it can only stop being one if we record what the distribution actually
    looked like each week alongside what happened next. Recording it costs
    nothing now and is the only thing that makes calibration possible
    later; without it, a future attempt to tune the bar has no data and
    would just be a differently-confident guess.
    """

    moves_considered: int
    best: float | None
    median: float | None
    p90: float | None
    bar_applied: float
    cleared_bar: bool


def _distribution(moves: list[CandidateMove], cleared: bool) -> DeltaDistribution:
    deltas = sorted((m.delta for m in moves), reverse=True)
    if not deltas:
        return DeltaDistribution(
            moves_considered=0,
            best=None,
            median=None,
            p90=None,
            bar_applied=MIN_DELTA_TO_RECOMMEND,
            cleared_bar=False,
        )
    return DeltaDistribution(
        moves_considered=len(deltas),
        best=deltas[0],
        median=deltas[len(deltas) // 2],
        p90=deltas[max(0, int(len(deltas) * 0.1) - 1)],
        bar_applied=MIN_DELTA_TO_RECOMMEND,
        cleared_bar=cleared,
    )


class TransferRecommendation(BaseModel):
    """Always fully populated, including when the answer is 'do nothing'.

    A roll is a real recommendation, not an empty result: it says the
    squad is fine, banks a transfer for next week, and still carries the
    armband call and the shortlist that was considered and rejected. An
    honest null beats a fabricated action — the same principle as
    `pipeline.NoConsensusEvidenceError`.
    """

    verdict: Verdict
    gameweek: int | None
    free_transfers: int
    recommended: CandidateMove | None
    shortlist: list[CandidateMove]
    forced_moves: list[CandidateMove]
    worth_considering: list[CandidateMove] = Field(
        default_factory=list,
        description=(
            "on a ROLL, moves with real backing that gain too little to spend the free transfer on"
        ),
    )
    hit_candidates: list[CandidateMove] = Field(
        default_factory=list,
        description=(
            "the strongest well-backed moves regardless of whether they clear the "
            "free-transfer bar, once every free transfer is planned. Presented for a human who is willing to take a -4; the "
            "system states the evidence and explicitly does NOT claim the hit is worth it."
        ),
    )
    follow_ups: list[CandidateMove] = Field(
        default_factory=list,
        description="further moves for the remaining free transfers, each assuming those before it",
    )
    delta_distribution: DeltaDistribution | None = None
    reasoning: str
    pricing_note: str
    unavailable_owned: list[str] = Field(default_factory=list)


def _club_counts(owned: list[Player]) -> dict[int, int]:
    counts: dict[int, int] = {}
    for p in owned:
        counts[p.team_id] = counts.get(p.team_id, 0) + 1
    return counts


def _respects_club_limit(out_player: Player, in_player: Player, counts: dict[int, int]) -> bool:
    if in_player.team_id == out_player.team_id:
        return True
    return counts.get(in_player.team_id, 0) + 1 <= MAX_PER_CLUB


def _availability_of(
    player_id: int, verdicts: dict[int, AvailabilityVerdict]
) -> tuple[Availability, float]:
    verdict = verdicts.get(player_id)
    if verdict is None:
        return Availability.AVAILABLE, 1.0
    return verdict.availability, verdict.multiplier


def build_moves(
    *,
    owned: list[Player],
    pool: list[Player],
    scores: dict[int, PlayerScore],
    verdicts: dict[int, AvailabilityVerdict],
    pricing: SquadPricing,
    starting_player_ids: set[int] | None = None,
) -> list[CandidateMove]:
    """Every legal single transfer, ranked best-first by the squad value added.

    Legality is three checks. Same position keeps the 2/5/5/3 quotas
    intact automatically and cannot break XI formation legality, so
    neither needs re-checking. Club limit is evaluated AFTER the swap.
    Affordability uses derived selling price, and is reported as
    UNVERIFIED rather than assumed when the derivation didn't reconcile.
    """
    owned_ids = {p.player_id for p in owned}
    # Absent XI information, treat everyone as starting — the conservative
    # reading, since it can only make an exclusion look MORE urgent.
    starting = owned_ids if starting_player_ids is None else starting_player_ids
    counts = _club_counts(owned)
    moves: list[CandidateMove] = []

    def coef_of(player: Player) -> float:
        _, multiplier = _availability_of(player.player_id, verdicts)
        return coefficient(player, scores.get(player.player_id), multiplier)

    pool_coefs = {p.player_id: coef_of(p) for p in pool}
    squad = [(p.position, coef_of(p)) for p in owned]
    value_now = squad_value(squad)

    for index, out_player in enumerate(owned):
        out_avail, _ = _availability_of(out_player.player_id, verdicts)
        out_score = scores.get(out_player.player_id)
        others = squad[:index] + squad[index + 1 :]
        budget = pricing.budget_for(out_player.player_id)

        for in_player in pool:
            if in_player.player_id in owned_ids:
                continue
            if in_player.position is not out_player.position:
                continue
            if not _respects_club_limit(out_player, in_player, counts):
                continue

            in_avail, _ = _availability_of(in_player.player_id, verdicts)
            if in_avail is Availability.EXCLUDED:
                continue

            if budget is None:
                affordability = Affordability.UNVERIFIED
            elif in_player.now_cost > budget:
                affordability = Affordability.TOO_EXPENSIVE
            elif not pricing.verified:
                affordability = Affordability.UNVERIFIED
            else:
                affordability = Affordability.AFFORDABLE

            if affordability is Affordability.TOO_EXPENSIVE:
                continue

            in_score = scores.get(in_player.player_id)
            in_coef = pool_coefs[in_player.player_id]
            delta = squad_value([*others, (in_player.position, in_coef)]) - value_now

            notes: list[str] = []
            if affordability is Affordability.UNVERIFIED:
                notes.append(
                    "affordability unverified — confirm in the FPL app before transferring"
                )

            moves.append(
                CandidateMove(
                    out_player_id=out_player.player_id,
                    out_name=out_player.web_name,
                    in_player_id=in_player.player_id,
                    in_name=in_player.web_name,
                    position=out_player.position,
                    delta=delta,
                    price_delta_m=in_player.price_m - out_player.price_m,
                    consensus_delta=(in_score.template if in_score else 0.0)
                    - (out_score.template if out_score else 0.0),
                    in_backers=in_score.supporters if in_score else 0,
                    in_detractors=in_score.detractors if in_score else 0,
                    out_backers=out_score.supporters if out_score else 0,
                    out_detractors=out_score.detractors if out_score else 0,
                    affordability=affordability,
                    budget_m=None if budget is None else budget / 10,
                    out_availability=out_avail,
                    in_availability=in_avail,
                    out_is_starting=out_player.player_id in starting,
                    forced=(
                        out_avail is Availability.EXCLUDED and out_player.player_id in starting
                    ),
                    notes=notes,
                )
            )

    # Equal value (two bench-only swaps, say) falls to the better incoming player.
    moves.sort(key=lambda m: (-m.delta, -pool_coefs[m.in_player_id], m.in_player_id))
    return moves


def _is_worth_it(move: CandidateMove) -> bool:
    return move.in_backers >= MIN_BACKERS_TO_RECOMMEND and move.delta >= MIN_DELTA_TO_RECOMMEND


def _follow_ups(
    first: CandidateMove,
    extra_transfers: int,
    *,
    owned: list[Player],
    pool: list[Player],
    scores: dict[int, PlayerScore],
    verdicts: dict[int, AvailabilityVerdict],
    pricing: SquadPricing,
    starting: set[int],
) -> list[CandidateMove]:
    """The next best moves for the other free transfers, each from the squad and
    bank the previous one leaves. Another unavailable starter comes first, as in
    the main decision. Stops at the first gap not worth closing, and never sells
    a player it just bought or buys back one it just sold."""
    by_id = {p.player_id: p for p in pool}
    bought: set[int] = set()
    sold: set[int] = set()
    plan: list[CandidateMove] = []
    move = first
    for _ in range(extra_transfers):
        budget = pricing.budget_for(move.out_player_id)
        if budget is None:
            break
        incoming = by_id[move.in_player_id]
        bought.add(incoming.player_id)
        sold.add(move.out_player_id)
        if move.out_player_id in starting:
            starting = (starting - {move.out_player_id}) | {incoming.player_id}
        owned = [p for p in owned if p.player_id != move.out_player_id] + [incoming]
        cost = incoming.now_cost
        paid = DerivedPrice(
            player_id=incoming.player_id,
            purchase_price=cost,
            now_cost=cost,
            selling_price=cost,
            source="this plan",
        )
        pricing = pricing.model_copy(
            update={
                "prices": {**pricing.prices, incoming.player_id: paid},
                "bank": budget - cost,
            }
        )
        moves = [
            m
            for m in build_moves(
                owned=owned,
                pool=pool,
                scores=scores,
                verdicts=verdicts,
                pricing=pricing,
                starting_player_ids=starting,
            )
            if m.out_player_id not in bought and m.in_player_id not in sold
        ]
        following = next((m for m in moves if m.forced), None) or next(
            (m for m in moves if _is_worth_it(m)), None
        )
        if following is None:
            break
        plan.append(following)
        move = following
    return plan


def _then(follow_ups: list[CandidateMove]) -> str:
    if not follow_ups:
        return ""
    swaps = ", then ".join(f"{m.out_name} -> {m.in_name}" for m in follow_ups)
    return f" You have more free transfers: next {swaps}."


def best_per_outgoing(moves: list[CandidateMove], limit: int) -> list[CandidateMove]:
    """One row per outgoing player, best-first.

    The raw ranking clusters: an unavailable or poorly-backed player has a
    depressed coefficient, so every swap involving them outranks everything
    else and the top of the list becomes five ways to replace one person.
    That is the right ANSWER but a poor SHORTLIST — the owner wants to see
    which of their fifteen is the weak link, not five variations on one.
    """
    seen: set[int] = set()
    out: list[CandidateMove] = []
    for move in moves:
        if move.out_player_id in seen:
            continue
        seen.add(move.out_player_id)
        out.append(move)
        if len(out) == limit:
            break
    return out


def _hit_candidates(moves: list[CandidateMove], limit: int = SHORTLIST_SIZE) -> list[CandidateMove]:
    """The strongest well-backed moves, whether or not they clear the bar.

    This list exists because refusing to price a -4 is the right call for
    the SYSTEM and a poor answer for a manager sitting near the bottom of
    their leagues, for whom passivity has its own cost. So: surface the
    evidence, rank it, and say plainly that the judgement is the owner's.
    What is NOT done here is inventing a threshold that claims the hit
    pays for itself — shares of creators carry no points unit, and a number that
    implied otherwise would be false precision.
    """
    backed = [m for m in moves if m.in_backers >= MIN_BACKERS_TO_RECOMMEND and m.delta > 0]
    return best_per_outgoing(backed, limit)


def recommend_transfer(
    *,
    owned: list[Player],
    pool: list[Player],
    scores: dict[int, PlayerScore],
    verdicts: dict[int, AvailabilityVerdict],
    pricing: SquadPricing,
    free_transfers: int | None,
    gameweek: int | None = None,
    starting_player_ids: set[int] | None = None,
) -> TransferRecommendation:
    """The whole decision: roll, use the free transfer, or fix a hole.

    `free_transfers=None` means the derivation refused to guess; treat it
    as 1, the true lower bound, since accrual guarantees at least one
    every gameweek. Say so in the output rather than silently assuming.
    """
    ft_note = ""
    if free_transfers is None:
        free_transfers = 1
        ft_note = " Free-transfer count could not be derived; assuming 1 (the guaranteed minimum)."

    moves = build_moves(
        owned=owned,
        pool=pool,
        scores=scores,
        verdicts=verdicts,
        pricing=pricing,
        starting_player_ids=starting_player_ids,
    )
    starting = {p.player_id for p in owned} if starting_player_ids is None else starting_player_ids
    unavailable = [
        p.web_name
        for p in owned
        if _availability_of(p.player_id, verdicts)[0] is Availability.EXCLUDED
    ]
    benched_unavailable = [
        p.web_name
        for p in owned
        if _availability_of(p.player_id, verdicts)[0] is Availability.EXCLUDED
        and p.player_id not in starting
    ]
    forced = [m for m in moves if m.forced]
    shortlist = best_per_outgoing(moves, SHORTLIST_SIZE)

    if not moves:
        return TransferRecommendation(
            verdict=Verdict.NO_LEGAL_MOVE,
            gameweek=gameweek,
            free_transfers=free_transfers,
            recommended=None,
            shortlist=[],
            forced_moves=[],
            delta_distribution=_distribution([], cleared=False),
            reasoning=(
                "No legal single transfer was found at all. With a full squad that usually "
                "means the candidate pool is empty — check that extraction actually ran for "
                "this gameweek." + ft_note
            ),
            pricing_note=pricing.note,
            unavailable_owned=unavailable,
        )

    # Facts first: an unavailable player is a hole in the XI, and fixing
    # it is the one case where a move is compelled rather than judged.
    if forced:
        best_forced = forced[0]
        follow_ups = _follow_ups(
            best_forced,
            free_transfers - 1,
            owned=owned,
            pool=pool,
            scores=scores,
            verdicts=verdicts,
            pricing=pricing,
            starting=starting,
        )
        # A further move only costs a hit once every free transfer is planned.
        transfers_left = free_transfers > 1 + len(follow_ups)
        plan = [best_forced, *follow_ups]
        planned = {m.in_player_id for m in plan} | {m.out_player_id for m in plan}
        other_moves = [
            m for m in moves if not m.forced and not {m.in_player_id, m.out_player_id} & planned
        ]
        return TransferRecommendation(
            verdict=Verdict.FORCED_MOVE,
            gameweek=gameweek,
            free_transfers=free_transfers,
            recommended=best_forced,
            shortlist=shortlist,
            forced_moves=forced[:SHORTLIST_SIZE],
            follow_ups=follow_ups,
            hit_candidates=[] if transfers_left else _hit_candidates(other_moves),
            delta_distribution=_distribution(moves, cleared=True),
            reasoning=(
                f"{best_forced.out_name} is unavailable AND in your starting XI, so this is "
                f"a move forced by facts "
                f"rather than a judgement call on form. Best available replacement is "
                f"{best_forced.in_name} (owned or backed by {best_forced.in_backers} creators)."
                + _then(follow_ups)
                + ft_note
            ),
            pricing_note=pricing.note,
            unavailable_owned=unavailable,
        )

    bench_note = ""
    if benched_unavailable:
        bench_note = (
            f" Note: {', '.join(benched_unavailable)} unavailable but BENCHED — that costs "
            f"autosub cover, not points, so it does not force a transfer."
        )

    well_backed = [m for m in moves if m.in_backers >= MIN_BACKERS_TO_RECOMMEND]
    best = well_backed[0] if well_backed else moves[0]

    if _is_worth_it(best):
        follow_ups = _follow_ups(
            best,
            free_transfers - 1,
            owned=owned,
            pool=pool,
            scores=scores,
            verdicts=verdicts,
            pricing=pricing,
            starting=starting,
        )
        return TransferRecommendation(
            verdict=Verdict.USE_FREE_TRANSFER,
            gameweek=gameweek,
            free_transfers=free_transfers,
            recommended=best,
            shortlist=shortlist,
            forced_moves=[],
            follow_ups=follow_ups,
            delta_distribution=_distribution(moves, cleared=True),
            reasoning=(
                f"The biggest gap to the creators' template is {best.in_name}: "
                f"{best.in_backers} creators own or back him, against {best.out_backers} for "
                f"{best.out_name}"
                + (
                    f", whom {best.out_detractors} creator(s) are selling or avoiding"
                    if best.out_detractors
                    else ""
                )
                + "."
                + _then(follow_ups)
                + bench_note
                + ft_note
            ),
            pricing_note=pricing.note,
            unavailable_owned=unavailable,
        )

    # Nothing cleared the bar. That is a real answer, and rolling banks
    # the transfer — worth more than a marginal move made for its own sake.
    considering = best_per_outgoing([m for m in well_backed if m.delta > 0], SHORTLIST_SIZE)
    why = (
        f"no affordable player that {MIN_BACKERS_TO_RECOMMEND} or more creators own or back "
        f"is missing from your squad"
        if not well_backed
        else (
            f"best available move ({best.out_name} -> {best.in_name}) gains only "
            f"{best.delta:+.2f}, below the {MIN_DELTA_TO_RECOMMEND} bar"
        )
    )
    return TransferRecommendation(
        verdict=Verdict.ROLL,
        gameweek=gameweek,
        free_transfers=free_transfers,
        recommended=None,
        shortlist=shortlist,
        forced_moves=[],
        worth_considering=considering,
        delta_distribution=_distribution(moves, cleared=False),
        reasoning=(
            f"Roll the transfer: {why}. "
            + (
                f"Banking it leaves {free_transfers + 1} for next gameweek."
                if free_transfers < MAX_FREE_TRANSFERS
                else f"You already hold the maximum of {MAX_FREE_TRANSFERS} for next gameweek."
            )
            + bench_note
            + ft_note
        ),
        pricing_note=pricing.note,
        unavailable_owned=unavailable,
    )

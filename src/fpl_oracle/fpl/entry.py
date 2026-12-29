"""My-squad awareness: what the owner actually owns, as of a given
gameweek, and how many free transfers they have to work with.

Everything in-season depends on this (ROADMAP.md, "My-squad awareness")
— the transfer recommender, price-change alerts, and the report's "my
squad" section all key off `MySquad`. Built on `fpl.client`'s raw
entry/picks/history/transfers fetches (all public, no auth) and
`fpl.players.PlayerDB` for player identity (position, name).

Two things this module is careful to get right, per the task spec:

1. SELLING PRICE IS NOT CURRENT PRICE. FPL sells a player at their
   purchase price plus half of any price rise since, rounded down (and at
   a loss with no such adjustment on a fall) — never at `now_cost`.
   Getting this wrong misstates the owner's available budget on every
   transfer decision. HOWEVER: the public `entry/{id}/event/{gw}/picks/`
   endpoint this module fetches from does NOT carry `purchase_price` or
   `selling_price` per pick — those fields exist only on the
   authenticated `my-team/{id}/` endpoint, which requires a logged-in FPL
   session and is out of scope for a "no auth" module (see this module's
   docstring note in the project report / PLAN.md for the full
   discrepancy against the original task spec). `OwnedPlayer` therefore
   carries these as `int | None`, always `None` for now — NEVER
   recomputed from `now_cost` as a stand-in, per the explicit instruction
   that doing so misstates budget. A follow-up that adds authenticated
   `my-team` access is the way to actually populate them.
2. FREE TRANSFERS ARE DERIVED, NOT GIVEN. No endpoint exposes "N free
   transfers available" directly. `derive_free_transfers` replays the
   season's `entry/history` (`current`, `event_transfers`) and
   `entry/transfers` records against the known accrual rule (+1/gameweek,
   capped at 5 per the fpl-domain skill's squad-rules section; a Wildcard or
   Free Hit week leaves the count unchanged, per the official rules) and cross-checks the
   two data sources against each other outside chip weeks. The replay
   restarts from the latest owner-confirmed count in
   `config/free_transfer_anchors.json`. Any gap or disagreement returns
   `None` with a reason attached rather than a guessed number the owner
   might act on.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field

from fpl_oracle.fpl import client
from fpl_oracle.fpl.players import PlayerDB, Position

logger = logging.getLogger(__name__)

# FPL numbers a squad's picks 1-15; 1-11 are the starting XI.
XI_SIZE = 11

ENTRY_ID_ENV_VAR = "FPL_ENTRY_ID"

# Bankable free-transfer cap — per the fpl-domain skill's squad-rules
# section ("1 free transfer per gameweek (bankable, cap has been 5)").
# The skill flags this as something to verify at season start; if FPL
# changes it again, update the skill first and this constant second.
FREE_TRANSFER_CAP = 5

# Chip names (as the API spells them, lowercase) that suspend free-transfer
# bookkeeping for the gameweek they're played. Official rules
# (fantasy.premierleague.com/en/help/rules, read 2026-12-14): "when playing
# either a Wildcard or your Free Hit chip, any saved free transfers are
# retained for the following Gameweek. If you had 2 saved free transfers, you
# will still have 2 saved free transfers the Gameweek after playing the chip."
# So the chip week neither spends nor accrues: the count is unchanged.
_FT_EXEMPT_CHIPS = frozenset({"wildcard", "freehit"})

# Owner-confirmed free-transfer counts, read off the FPL app. Each entry
# says "heading INTO gameweek N (before its transfers) the owner had K free
# transfers". The replay restarts from the latest anchor at or before the
# target, so an early-season rule ambiguity (e.g. how a wildcard week affects
# the bank) cannot leak into current numbers. Update it whenever the owner
# reads the count off the app; the file is committed so the history is kept.
FT_ANCHORS_PATH = Path(__file__).resolve().parents[3] / "config" / "free_transfer_anchors.json"


class EntryIdNotConfiguredError(RuntimeError):
    """Raised by `get_entry_id` when FPL_ENTRY_ID isn't set. The id is
    public data, not a secret, but lives in `.env` for convenience
    alongside the project's other configuration."""

    def __init__(self) -> None:
        super().__init__(
            f"{ENTRY_ID_ENV_VAR} is not set. This is the owner's public FPL manager "
            "id, not a secret — find it by logging into fantasy.premierleague.com, "
            "opening 'Points' or 'Transfers', and reading the number in the URL: "
            "fantasy.premierleague.com/entry/<ID>/event/1. Set it in .env as "
            f"{ENTRY_ID_ENV_VAR}=<ID>, the same way the project's other config lives "
            "there."
        )


def get_entry_id() -> int:
    """Read the owner's FPL entry id from `FPL_ENTRY_ID` in the
    environment (`.env`, via python-dotenv — same convention as
    `extract/extractor.py`'s `load_dotenv()` use). Never hardcoded: this
    id is owner-specific, and the module must work for whoever's `.env`
    it's running against.
    """
    load_dotenv()
    raw = os.environ.get(ENTRY_ID_ENV_VAR)
    if raw is None or not raw.strip():
        raise EntryIdNotConfiguredError()
    try:
        return int(raw.strip())
    except ValueError as e:
        raise ValueError(f"{ENTRY_ID_ENV_VAR}={raw!r} is not a valid integer entry id.") from e


class OwnedPlayer(BaseModel):
    """One of the manager's 15 owned players for a given gameweek."""

    player_id: int
    web_name: str
    position: Position
    is_starting: bool
    is_captain: bool
    is_vice_captain: bool
    multiplier: int
    # Tenths of a million, matching `now_cost`'s convention. Always None
    # today — see the module docstring, point 1: the public picks
    # endpoint doesn't carry these fields, and this module never
    # recomputes them from `now_cost` as a substitute.
    purchase_price: int | None
    selling_price: int | None

    @property
    def purchase_price_m(self) -> float | None:
        return None if self.purchase_price is None else self.purchase_price / 10

    @property
    def selling_price_m(self) -> float | None:
        return None if self.selling_price is None else self.selling_price / 10


class MySquad(BaseModel):
    """The manager's 15 picks for `gameweek`, plus budget and
    free-transfer state.

    `bank` and `team_value` are read from the picks payload's own
    `entry_history` sub-object (exact for THIS gameweek), not from
    `entry/{id}/`'s `last_deadline_bank/value` (which only ever reflects
    the manager's MOST RECENT deadline — the wrong source once a report
    is built for a past gameweek).

    `free_transfers` is the count available for the next deadline — the next
    transfer decision — not for `gameweek` itself, since the picks for
    `gameweek` are already locked in by the time they're public. `None`
    when it couldn't be reliably derived; see `derive_free_transfers`.
    """

    entry_id: int
    gameweek: int
    team_name: str
    players: list[OwnedPlayer]
    bank: int
    team_value: int
    free_transfers: int | None
    free_transfers_note: str

    @property
    def bank_m(self) -> float:
        return self.bank / 10

    @property
    def team_value_m(self) -> float:
        return self.team_value / 10


def build_my_squad(
    *,
    entry_id: int,
    gameweek: int,
    team_name: str,
    picks: client.PicksResponse,
    player_db: PlayerDB,
    free_transfers: int | None,
    free_transfers_note: str,
) -> MySquad:
    """Pure assembly of a `MySquad` from an already-fetched picks payload
    — no I/O, fully unit-testable (mirrors `PlayerDB.from_bootstrap` vs
    `PlayerDB.load`'s pure/network split in `fpl.players`)."""
    owned: list[OwnedPlayer] = []
    for pick in picks.picks:
        player = player_db.get(pick.element)
        if player is None:
            # A player id the picks payload references but the current
            # PlayerDB doesn't know — a stale/mismatched bootstrap-static
            # snapshot, not a crash condition. Skip rather than fabricate
            # an identity for it.
            continue
        owned.append(
            OwnedPlayer(
                player_id=player.player_id,
                web_name=player.web_name,
                position=player.position,
                # position, NOT multiplier. Under Bench Boost every one of
                # the 15 picks has multiplier >= 1, so `multiplier > 0`
                # reports all 15 as starters and the bench flag vanishes on
                # exactly the gameweek it matters most. FPL numbers picks
                # 1-11 as the XI and 12-15 as the bench, and that holds
                # under every chip. (Autosubs are already reflected in the
                # picks array, so position and multiplier agree there.)
                is_starting=pick.position <= XI_SIZE,
                is_captain=pick.is_captain,
                is_vice_captain=pick.is_vice_captain,
                multiplier=pick.multiplier,
                purchase_price=None,
                selling_price=None,
            )
        )

    return MySquad(
        entry_id=entry_id,
        gameweek=gameweek,
        team_name=team_name,
        players=owned,
        bank=picks.entry_history.bank,
        team_value=picks.entry_history.value,
        free_transfers=free_transfers,
        free_transfers_note=free_transfers_note,
    )


def fetch_my_squad(entry_id: int, gameweek: int, player_db: PlayerDB) -> MySquad | None:
    """Fetch and assemble the squad `entry_id` holds after `gameweek`. Returns
    None — cleanly, never raising — when picks for that gameweek aren't public
    yet (pre-deadline); see `client.get_picks`.

    A Free Hit squad lasts one gameweek, then FPL gives the previous one back.
    So after a Free Hit this is the squad, bank and value of the last gameweek
    without one, and the returned `gameweek` says which. Free transfers are
    still counted up to `gameweek + 1`.
    """
    held = gameweek
    picks = client.get_picks(entry_id, held)
    # A loop, because the two halves' Free Hits can fall in consecutive gameweeks.
    while picks is not None and picks.active_chip == "freehit" and held > 1:
        held -= 1
        picks = client.get_picks(entry_id, held)
    if picks is None:
        return None

    entry_summary = client.get_entry(entry_id)
    team_name = entry_summary.team_name if entry_summary is not None else f"entry {entry_id}"

    ft_result = fetch_free_transfers(entry_id, target_gameweek=gameweek + 1)

    return build_my_squad(
        entry_id=entry_id,
        gameweek=held,
        team_name=team_name,
        picks=picks,
        player_db=player_db,
        free_transfers=ft_result.free_transfers,
        free_transfers_note=ft_result.note,
    )


class FreeTransferResult(BaseModel):
    free_transfers: int | None
    note: str


def derive_free_transfers(
    *,
    target_gameweek: int,
    started_event: int,
    history: list[client.GameweekHistory],
    chips: list[client.ChipPlay],
    transfers: list[client.TransferRecord],
    anchors: Mapping[int, int] | None = None,
) -> FreeTransferResult:
    """Replay the accrual rule (see module docstring, point 2) across
    every completed gameweek from `started_event` up to
    `target_gameweek - 1`, returning the free transfers available for
    `target_gameweek`.

    Pure — no I/O — takes already-fetched, already-parsed history: this
    is the piece that's actually a claim about FPL's rules, so it's the
    piece that gets tested in isolation.

    Refuses to guess: returns `free_transfers=None` (with a `note`
    explaining why) whenever the inputs can't support a confident replay
    — a gap in the gameweek history, or the transfers log and history's
    own `event_transfers` count disagreeing for some gameweek.
    """
    if target_gameweek <= started_event:
        return FreeTransferResult(
            free_transfers=None,
            note=(
                f"gameweek {target_gameweek} is at or before the manager's first "
                f"gameweek ({started_event}) — free-transfer accounting hasn't started yet"
            ),
        )

    # Restart from the latest owner-confirmed anchor at or before the target.
    anchor_gw = max(
        (g for g in (anchors or {}) if started_event < g <= target_gameweek), default=None
    )
    if anchors and anchor_gw == target_gameweek:
        return FreeTransferResult(
            free_transfers=anchors[anchor_gw],
            note=f"owner-confirmed count for GW{target_gameweek} (config/free_transfer_anchors.json)",
        )

    replay_start = started_event if anchor_gw is None else anchor_gw
    required_events = list(range(replay_start, target_gameweek))
    by_event = {h.event: h for h in history}
    missing = [gw for gw in required_events if gw not in by_event]
    if missing:
        return FreeTransferResult(
            free_transfers=None,
            note=(
                f"missing gameweek history for GW{missing} — cannot reliably replay "
                "free-transfer accrual across a gap"
            ),
        )

    chip_by_event = {c.event: c.name.lower() for c in chips}
    transfers_by_event: dict[int, int] = {}
    for t in transfers:
        transfers_by_event[t.event] = transfers_by_event.get(t.event, 0) + 1

    # Starting stock: FPL grants 1 free transfer for the gameweek right
    # after the manager's first (gameweek 1 itself, or `started_event` for
    # a manager who joined mid-season, is initial squad selection, not a
    # transfer week).
    free_transfers = 1 if anchor_gw is None or not anchors else anchors[anchor_gw]
    for gw in required_events:
        if gw == started_event:
            continue
        gw_history = by_event[gw]
        made = transfers_by_event.get(gw, 0)
        chip = chip_by_event.get(gw)
        # In a wildcard / free-hit week the public history reports 0
        # event_transfers while the transfers log lists every swap, so the
        # two sources legitimately disagree there. The week neither costs, draws
        # down nor accrues, so the disagreement is not an error.
        if chip not in _FT_EXEMPT_CHIPS and made != gw_history.event_transfers:
            return FreeTransferResult(
                free_transfers=None,
                note=(
                    f"transfers log ({made}) and history event_transfers "
                    f"({gw_history.event_transfers}) disagree for GW{gw} — derivation "
                    "aborted rather than guessed"
                ),
            )
        if chip in _FT_EXEMPT_CHIPS:
            # Official rule: saved transfers are "retained for the following
            # Gameweek" -- 2 saved before the chip means 2 after. No +1.
            continue
        free_transfers = max(free_transfers - made, 0)
        free_transfers = min(free_transfers + 1, FREE_TRANSFER_CAP)

    return FreeTransferResult(
        free_transfers=free_transfers,
        note=(
            f"derived by replaying {len(required_events)} completed gameweek(s) of "
            "transfer history against the +1/gameweek, cap-5 accrual rule (chip weeks leave the count unchanged)"
            + (
                ""
                if anchor_gw is None
                else f", starting from the owner-confirmed count for GW{anchor_gw}"
            )
        ),
    )


class _AnchorFile(BaseModel):
    """Shape of config/free_transfer_anchors.json; validation here is the
    whole point, since a silently-misread owner-confirmed number would be
    worse than none."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    comment: str | None = Field(default=None, alias="_comment")
    entries: dict[
        str,
        dict[
            Annotated[int, Field(ge=1, le=38)],
            Annotated[int, Field(ge=1, le=FREE_TRANSFER_CAP, strict=True)],
        ],
    ]


def load_ft_anchors(entry_id: int, path: Path = FT_ANCHORS_PATH) -> dict[int, int]:
    """Owner-confirmed free-transfer counts for `entry_id` (gameweek -> count).

    Read the number off the app BEFORE queuing any transfer for that gameweek
    (the app shows what is left, not what was available). A missing file means
    "no anchors" (logged, since it silently weakens the derivation); a
    malformed file raises, and `fetch_free_transfers` turns that into
    `free_transfers=None` with a note.
    """
    if not path.exists():
        logger.warning(
            "free-transfer anchors file not found at %s; replaying from the season start", path
        )
        return {}
    parsed = _AnchorFile.model_validate(json.loads(path.read_text(encoding="utf-8")))
    return dict(parsed.entries.get(str(entry_id), {}))


def fetch_free_transfers(entry_id: int, target_gameweek: int) -> FreeTransferResult:
    """Thin network wrapper around `derive_free_transfers`: fetches the
    entry summary (for `started_event`), history (for `current` +
    `chips`), and the transfer log, then delegates."""
    entry_summary = client.get_entry(entry_id)
    if entry_summary is None:
        return FreeTransferResult(
            free_transfers=None, note=f"entry {entry_id} not found — cannot derive free transfers"
        )

    history = client.get_entry_history(entry_id)
    if history is None:
        return FreeTransferResult(
            free_transfers=None,
            note=f"entry {entry_id} has no history data — cannot derive free transfers",
        )

    transfers = client.get_transfers(entry_id)

    try:
        anchors = load_ft_anchors(entry_id)
    except (ValueError, OSError) as e:
        return FreeTransferResult(
            free_transfers=None,
            note=f"free-transfer anchors file is unreadable or invalid ({e}) — not guessing",
        )

    return derive_free_transfers(
        target_gameweek=target_gameweek,
        started_event=entry_summary.started_event,
        history=history.current,
        chips=history.chips,
        transfers=transfers,
        anchors=anchors,
    )

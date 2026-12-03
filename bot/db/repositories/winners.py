"""Winners repository."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from bot.db.models import Application, ParticipantTotal, User, Winner


@dataclass(frozen=True)
class WinnerParticipant:
    """Winner with the participant data the admin card needs."""

    winner: Winner
    application: Application
    user: User
    tickets_issued: int
    confirmed_amount: Decimal


async def count_for_raffle(session: AsyncSession, raffle_id: int) -> int:
    stmt = select(func.count()).select_from(Winner).where(Winner.raffle_id == raffle_id)
    return int((await session.execute(stmt)).scalar_one())


async def list_for_raffle(session: AsyncSession, raffle_id: int) -> list[Winner]:
    stmt = (
        select(Winner)
        .where(Winner.raffle_id == raffle_id)
        .options(selectinload(Winner.application))
        .order_by(Winner.place)
    )
    return list((await session.execute(stmt)).scalars())


def _load_with_participants(raffle_id: int):
    return (
        select(Winner)
        .where(Winner.raffle_id == raffle_id)
        .options(
            selectinload(Winner.application).selectinload(Application.user),
        )
        .order_by(Winner.place)
    )


async def participant_info_for_raffle(
    session: AsyncSession, raffle_id: int
) -> list[WinnerParticipant]:
    """Winners of a raffle with the owner's totals, in place order."""
    winners = list((await session.execute(_load_with_participants(raffle_id))).scalars())
    totals_rows = (
        await session.execute(
            select(ParticipantTotal).where(ParticipantTotal.raffle_id == raffle_id)
        )
    ).scalars()
    totals = {(row.raffle_id, row.user_id): row for row in totals_rows}

    result: list[WinnerParticipant] = []
    for winner in winners:
        application = winner.application
        user = application.user
        total = totals.get((raffle_id, user.id))
        result.append(
            WinnerParticipant(
                winner=winner,
                application=application,
                user=user,
                tickets_issued=total.tickets_issued if total else 0,
                confirmed_amount=total.confirmed_amount if total else Decimal("0.00"),
            )
        )
    return result


async def participant_info_for_place(
    session: AsyncSession, raffle_id: int, place: int
) -> WinnerParticipant | None:
    stmt = _load_with_participants(raffle_id).where(Winner.place == place)
    winner = (await session.execute(stmt)).scalar_one_or_none()
    if winner is None:
        return None
    application = winner.application
    user = application.user
    total = await session.get(ParticipantTotal, {"raffle_id": raffle_id, "user_id": user.id})
    return WinnerParticipant(
        winner=winner,
        application=application,
        user=user,
        tickets_issued=total.tickets_issued if total else 0,
        confirmed_amount=total.confirmed_amount if total else Decimal("0.00"),
    )


async def get_by_place(session: AsyncSession, raffle_id: int, place: int) -> Winner | None:
    stmt = select(Winner).where(Winner.raffle_id == raffle_id, Winner.place == place)
    return (await session.execute(stmt)).scalar_one_or_none()


async def create(session: AsyncSession, **values) -> Winner:
    winner = Winner(**values)
    session.add(winner)
    await session.flush()
    return winner


async def delete_all(session: AsyncSession, raffle_id: int) -> None:
    for winner in await list_for_raffle(session, raffle_id):
        await session.delete(winner)
    await session.flush()

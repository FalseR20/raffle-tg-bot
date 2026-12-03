"""End-to-end dispatch smoke tests with a fake Telegram transport."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from aiogram import Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import CallbackQuery, Chat, Document, Message, Update
from aiogram.types import User as TgUser
from sqlalchemy import select

from bot.config import Settings
from bot.db.enums import ApplicationStatus
from bot.db.models import Application, User
from bot.handlers import admin, common, my, participant, receipts, relay, review
from bot.middlewares.auth import AuthMiddleware
from bot.middlewares.db import DbSessionMiddleware
from bot.middlewares.throttle import ThrottleMiddleware
from bot.services.ratelimit import RateLimiter
from bot.texts.markdown import validate_markdown_v2
from tests.helpers import make_organization, make_raffle

pytestmark = pytest.mark.integration


class FakeBot:
    def __init__(self) -> None:
        self.messages: list[tuple[int, str, dict]] = []
        self.answered: list[str] = []
        self.sent_count = 0
        self.edit_count = 0
        self.id = 999
        self.username = "test_bot"

    async def __call__(self, method, *args, **kwargs):
        name = type(method).__name__
        if name == "AnswerCallbackQuery":
            self.answered.append(getattr(method, "text", None) or "")
            return True
        if name == "SendMessage":
            return await self.send_message(
                method.chat_id,
                method.text or "",
                reply_markup=method.reply_markup,
            )
        return SimpleNamespace(message_id=1)

    async def send_message(self, chat_id, text, **kwargs):
        if kwargs.get("parse_mode") == "MarkdownV2":
            validate_markdown_v2(text)
        self.sent_count += 1
        self.messages.append((chat_id, text, kwargs))
        return Message(
            message_id=len(self.messages),
            date=datetime.now(UTC),
            chat=Chat(id=chat_id, type="private"),
        )

    async def edit_message_text(self, text, chat_id, message_id, **kwargs):
        if kwargs.get("parse_mode") == "MarkdownV2":
            validate_markdown_v2(text)
        self.edit_count += 1
        self.messages.append((chat_id, text, kwargs))
        return Message(
            message_id=message_id,
            date=datetime.now(UTC),
            chat=Chat(id=chat_id, type="private"),
        )

    async def answer_callback_query(self, callback_query_id, text=None, **kwargs):
        self.answered.append(text or "")
        return True

    async def me(self):
        return SimpleNamespace(username=self.username)

    async def send_photo(self, *args, **kwargs):
        if kwargs.get("parse_mode") == "MarkdownV2" and kwargs.get("caption"):
            validate_markdown_v2(kwargs["caption"])
        return SimpleNamespace(message_id=1)

    async def send_document(self, *args, **kwargs):
        if kwargs.get("parse_mode") == "MarkdownV2" and kwargs.get("caption"):
            validate_markdown_v2(kwargs["caption"])
        return SimpleNamespace(message_id=1)

    async def get_chat(self, chat_id):
        return SimpleNamespace(id=chat_id)

    async def download(self, file_id, destination):
        destination.write(_pdf_bytes())
        return destination

    async def edit_message_caption(self, *args, **kwargs):
        return True


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    async def put(self, key, data, *, content_type):
        self.objects[key] = data
        return "etag"

    async def get(self, key):
        return self.objects[key]

    async def delete(self, key):
        self.objects.pop(key, None)


def _pdf_bytes() -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    import io

    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _user(user_id: int, first_name: str = "Иван") -> TgUser:
    return TgUser(id=user_id, is_bot=False, first_name=first_name, username=f"u{user_id}")


def _message(user_id: int, text: str, update_id: int) -> Update:
    user = _user(user_id)
    message = Message(
        message_id=update_id,
        date=datetime.now(UTC),
        chat=Chat(id=user_id, type="private"),
        from_user=user,
        text=text,
    )
    return Update(update_id=update_id, message=message)


def _callback(user_id: int, data: str, update_id: int) -> Update:
    user = _user(user_id)
    callback = CallbackQuery(
        id=str(update_id),
        from_user=user,
        chat_instance="chat",
        data=data,
        message=Message(
            message_id=update_id,
            date=datetime.now(UTC),
            chat=Chat(id=user_id, type="private"),
            from_user=user,
            text="button",
        ),
    )
    return Update(update_id=update_id, callback_query=callback)


def build_dispatcher(session_factory, env: Settings):
    dp = Dispatcher(storage=MemoryStorage())
    dp.update.outer_middleware(DbSessionMiddleware(session_factory))
    dp.update.outer_middleware(AuthMiddleware(env))
    dp.update.outer_middleware(ThrottleMiddleware(RateLimiter()))
    dp.workflow_data.update(env_settings=env, limiter=RateLimiter(), storage=FakeStorage())
    dp.include_router(common.router)
    dp.include_router(admin.admin_router)
    dp.include_router(my.router)
    dp.include_router(review.router)
    dp.include_router(relay.router)
    dp.include_router(participant.router)
    dp.include_router(receipts.router)
    return dp


async def test_dispatch_smoke(session_factory, env_settings, monkeypatch):
    from bot.services import notifications

    original_send_text = notifications.send_text

    async def strict_send_text(bot, chat_id, text, **kwargs):
        validate_markdown_v2(text)
        return await original_send_text(bot, chat_id, text, **kwargs)

    monkeypatch.setattr(notifications, "send_text", strict_send_text)

    bot = FakeBot()
    dp = build_dispatcher(session_factory, env_settings)

    await dp.feed_update(bot, _message(500, "/start", 1))
    assert bot.messages
    assert "Сейчас нет активного розыгрыша" in bot.messages[-1][1]
    async with session_factory() as session:
        created = await session.get(User, 500)
        assert created is not None
        assert created.username is None
        assert created.first_name == ""

    async with session_factory() as session:
        org = await make_organization(session)
        raffle = await make_raffle(session, organizations=[org])
        await session.commit()

    bot.messages.clear()
    await dp.feed_update(bot, _message(500, "/start", 2))
    text = bot.messages[-1][1]
    assert "Тетрадь с полями" in text
    assert "«Принимаю»" in text
    assert "Правила розыгрыша" not in text

    bot.messages.clear()
    await dp.feed_update(bot, _message(100, "/admin", 3))
    assert any("Админ" in text for _, text, _ in bot.messages)

    bot.messages.clear()
    bot.sent_count = 0
    bot.edit_count = 0
    await dp.feed_update(bot, _callback(100, "adm:menu", 4))
    assert any("Выберите раздел" in text for _, text, _ in bot.messages)
    assert bot.edit_count == 1
    assert bot.sent_count == 0

    bot.messages.clear()
    await dp.feed_update(bot, _message(500, "/admin", 5))
    assert any("нет доступа" in text for _, text, _ in bot.messages)

    bot.messages.clear()
    await dp.feed_update(bot, _callback(500, "consent:accept", 6))
    async with session_factory() as session:
        consented = await session.get(User, 500)
        assert consented is not None
        assert consented.username == "u500"
        assert consented.privacy_accepted_at is not None
    await dp.feed_update(bot, _callback(500, "publish:no", 7))
    assert any("Выберите организацию" in text for _, text, _ in bot.messages)

    bot.messages.clear()
    await dp.feed_update(bot, _callback(500, f"org:{org.id}", 8))
    assert any("Код платежа" in text for _, text, _ in bot.messages)

    bot.messages.clear()
    bot.sent_count = 0
    bot.edit_count = 0
    await dp.feed_update(bot, _message(500, "9", 9))
    assert any("После проверки чека" in text for _, text, _ in bot.messages)
    assert any("Дальше: пришлите чек" in text for _, text, _ in bot.messages)
    assert bot.edit_count == 0
    assert bot.sent_count == 1

    bot.messages.clear()
    bot.sent_count = 0
    bot.edit_count = 0
    pdf = _pdf_bytes()
    user = _user(500)
    document_message = Message(
        message_id=11,
        date=datetime.now(UTC),
        chat=Chat(id=500, type="private"),
        from_user=user,
        document=Document(
            file_id="file-id",
            file_unique_id="unique-id",
            file_name="receipt.pdf",
            mime_type="application/pdf",
            file_size=len(pdf),
        ),
    )
    await dp.feed_update(bot, Update(update_id=11, message=document_message))
    assert any("отправлена на проверку" in text for _, text, _ in bot.messages)
    assert bot.edit_count == 0

    bot.messages.clear()
    async with session_factory() as session:
        pending = (
            await session.execute(
                select(Application).where(
                    Application.user_id == 500,
                    Application.status == ApplicationStatus.PENDING_REVIEW,
                )
            )
        ).scalar_one()
        application_id = pending.id

    await dp.feed_update(bot, _callback(100, f"rev:confirm:{application_id}", 13))
    assert any("Подтвердить оплату" in text for _, text, _ in bot.messages)
    await dp.feed_update(bot, _callback(100, f"rev:confirm_yes:{application_id}", 14))
    assert any("Оплата подтверждена" in text for _, text, _ in bot.messages)

    bot.messages.clear()
    await dp.feed_update(bot, _message(500, "/my", 15))
    summary = "\n".join(text for _, text, _ in bot.messages)
    assert "Подтверждённая сумма" in summary
    assert "1 билет" in summary

    bot.answered.clear()
    await dp.feed_update(bot, _callback(500, "adm:menu", 16))
    assert any("нет доступа" in text for text in bot.answered)

    # Admin wizard: one-tap defaults instead of typing "-".
    bot.messages.clear()
    bot.sent_count = 0
    bot.edit_count = 0
    await dp.feed_update(bot, _callback(100, "adm:raffle_new", 17))
    for update_id, text in (
        (18, "QoL raffle"),
        (19, "Описание QoL"),
        (20, "5"),
    ):
        await dp.feed_update(bot, _message(100, text, update_id))
    await dp.feed_update(bot, _callback(100, "rw:default:min_amount", 21))
    assert any("количество призов" in text for _, text, _ in bot.messages)
    assert bot.sent_count == 0
    assert bot.edit_count == 5
    await dp.feed_update(bot, _message(100, "1", 22))
    await dp.feed_update(bot, _message(100, "01.01.2027 10:00", 23))
    await dp.feed_update(bot, _message(100, "01.02.2027 10:00", 24))
    await dp.feed_update(bot, _callback(100, "rw:default:channel_url", 25))
    assert any("название канала" in text for _, text, _ in bot.messages)
    await dp.feed_update(bot, _callback(100, "rw:default:channel_title", 26))
    assert any("Выберите организации" in text for _, text, _ in bot.messages)
    bot.messages.clear()
    await dp.feed_update(bot, _callback(100, "rw:org_done", 27))
    assert any("Цена билета" in text for _, text, _ in bot.messages)
    assert any("Черновик" not in text for _, text, _ in bot.messages)

    # Organization wizard: skip topic and contact with buttons.
    bot.messages.clear()
    await dp.feed_update(bot, _callback(100, "adm:org_new", 28))
    for update_id, text in (
        (29, "QoL Organization"),
        (30, "Описание"),
        (31, "-1001234567890"),
    ):
        await dp.feed_update(bot, _message(100, text, update_id))
    await dp.feed_update(bot, _callback(100, "orgwiz:default:thread", 32))
    assert any("контактную ссылку" in text for _, text, _ in bot.messages)
    await dp.feed_update(bot, _callback(100, "orgwiz:default:contact", 33))
    assert any("Организация создана" in text for _, text, _ in bot.messages)

    bot.messages.clear()
    await dp.feed_update(bot, _callback(100, "adm:methods", 34))
    assert any("Организации" in text for _, text, _ in bot.messages)
    await dp.feed_update(bot, _callback(100, f"adm:methods:{org.id}", 35))
    assert any("Способы оплаты" in text for _, text, _ in bot.messages)

    bot.messages.clear()
    await dp.feed_update(bot, _callback(100, f"adm:method_new:{org.id}", 36))
    assert any("название способа" in text for _, text, _ in bot.messages)
    await dp.feed_update(bot, _message(100, "Карта BYN", 37))
    assert any("инструкцию" in text for _, text, _ in bot.messages)
    await dp.feed_update(bot, _message(100, "Карта: `1234`", 38))
    assert any("Способ оплаты создан" in text for _, text, _ in bot.messages)

    # Exercise read-only admin screens; strict_send_text rejects invalid markup.
    for update_id, callback_data in (
        (39, f"adm:app:{application_id}"),
        (40, "adm:stats"),
        (41, "adm:participants"),
        (42, "adm:audit"),
        (43, "adm:integrity"),
        (44, "adm:settings"),
        (45, "adm:exports"),
        (46, "adm:role_add_id:org_rep"),
        (47, "adm:roles"),
        (48, "adm:roles_reps"),
        (49, "adm:invites"),
        (50, f"adm:org:{org.id}"),
        (51, "adm:method:1"),
        (52, "adm:markup_help"),
        (53, "adm:setting:support_contact"),
        (54, "adm:setting_clear:support_contact"),
        (55, f"adm:export_raffle:{raffle.id}"),
    ):
        await dp.feed_update(bot, _callback(100, callback_data, update_id))

    # Participant card offers a direct chat button above the back button.
    bot.messages.clear()
    await dp.feed_update(bot, _callback(100, "adm:part:500", 1000))
    card_markup = bot.messages[-1][2]["reply_markup"]
    assert card_markup.inline_keyboard[0][0].text == "✍️ Написать"
    assert card_markup.inline_keyboard[0][0].url == "https://t.me/u500"
    assert card_markup.inline_keyboard[-1][0].callback_data == "adm:participants"

    # Bot-relayed messaging: the admin writes, the participant answers.
    bot.messages.clear()
    await dp.feed_update(bot, _callback(100, "adm:talk:500", 1001))
    assert any("Сообщение участнику" in text for _, text, _ in bot.messages)

    bot.messages.clear()
    await dp.feed_update(bot, _message(100, "Здравствуйте, нужен новый чек", 1002))
    delivered = next(call for call in bot.messages if call[0] == 500)
    assert "нужен новый чек" in delivered[1]
    reply_button = delivered[2]["reply_markup"].inline_keyboard[0][0]
    assert reply_button.callback_data == "relay:reply:100:500"

    bot.messages.clear()
    await dp.feed_update(bot, _callback(500, "relay:reply:100:500", 1003))
    assert any(call[0] == 500 for call in bot.messages)

    bot.messages.clear()
    await dp.feed_update(bot, _message(500, "Отправил новый чек", 1004))
    answer = next(call for call in bot.messages if call[0] == 100)
    assert "Отправил новый чек" in answer[1]
    assert answer[2]["reply_markup"].inline_keyboard[0][0].callback_data == "adm:talk:500"

    # Finish the raffle, record a winner and expose results to the participant.
    await dp.feed_update(bot, _callback(100, f"adm:raffle_stop_yes:{raffle.id}", 56))
    await dp.feed_update(bot, _callback(100, f"adm:raffle_finish_yes:{raffle.id}:0", 57))
    await dp.feed_update(bot, _callback(100, f"adm:winner_add:{raffle.id}", 58))
    await dp.feed_update(bot, _message(100, "1", 59))
    await dp.feed_update(bot, _message(100, "1", 60))
    assert any("Победители" in text for _, text, _ in bot.messages)

    # A finished (not archived) raffle is still the current one for admin views:
    # participants, the participant card and the detailed winners screen.
    bot.answered.clear()
    bot.messages.clear()
    await dp.feed_update(bot, _callback(100, "adm:participants", 1500))
    assert "Нет текущего розыгрыша" not in bot.answered
    assert any("завершён" in text for _, text, _ in bot.messages)

    bot.answered.clear()
    bot.messages.clear()
    await dp.feed_update(bot, _callback(100, "adm:part:500", 1501))
    card_text = bot.messages[-1][1]
    assert "Нет текущего розыгрыша" not in bot.answered
    assert "Иван" in card_text
    assert "Победитель" in card_text
    card_markup = bot.messages[-1][2]["reply_markup"]
    assert card_markup.inline_keyboard[0][0].url == "https://t.me/u500"
    assert card_markup.inline_keyboard[-1][0].callback_data == "adm:participants"

    bot.messages.clear()
    await dp.feed_update(bot, _callback(100, f"adm:winners:{raffle.id}", 1502))
    winners_text = bot.messages[-1][1]
    assert "1 место · билет 1" in winners_text
    assert "@u500" in winners_text
    assert "Билетов:" in winners_text
    winners_markup = bot.messages[-1][2]["reply_markup"]
    assert winners_markup.inline_keyboard[0][0].callback_data == "adm:part:500"
    assert winners_markup.inline_keyboard[0][1].callback_data == "adm:talk:500"

    bot.messages.clear()
    await dp.feed_update(bot, _callback(100, "adm:talk:500", 1503))
    assert any("Сообщение участнику" in text for _, text, _ in bot.messages)

    bot.messages.clear()
    await dp.feed_update(bot, _message(500, "/my", 61))
    results = "\n".join(text for _, text, _ in bot.messages)
    assert "Итоги" in results
    assert "1 место — билет 1" in results
    assert "Ваш результат" in results

    bot.messages.clear()
    await dp.feed_update(bot, _callback(500, "my:results", 62))
    assert any("Итоги" in text for _, text, _ in bot.messages)

    await dp.feed_update(bot, _callback(100, f"adm:raffle_archive_yes:{raffle.id}", 63))

    # After archiving, the finished raffle no longer counts as "current" for admin
    # lookups; the remaining non-archived raffle (a draft) takes over.
    bot.messages.clear()
    await dp.feed_update(bot, _callback(100, "adm:participants", 64))
    assert not any("Победители" in text for _, text, _ in bot.messages)

    bot.messages.clear()
    await dp.feed_update(bot, _message(500, "/my", 65))
    assert any("Итоги" in text for _, text, _ in bot.messages)

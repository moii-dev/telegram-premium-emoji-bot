from html.parser import HTMLParser
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import SendDocument, SendMessage

from bot import emoji, keyboards, templates
from bot.middleware import VisualFallback
from services.image_processor import Options


@pytest.fixture
def catalog(monkeypatch):
    monkeypatch.setattr(emoji, "CATALOG", dict(emoji.DEFAULT_CATALOG))


class TelegramHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.emoji_ids = []

    def handle_starttag(self, tag, attrs):
        assert tag in {"b", "a", "tg-emoji"}
        self.stack.append(tag)
        if tag == "tg-emoji":
            eid = dict(attrs)["emoji-id"]
            assert eid in {entry[0] for entry in emoji.DEFAULT_CATALOG.values()}
            self.emoji_ids.append(eid)

    def handle_endtag(self, tag):
        assert self.stack.pop() == tag


def test_templates_are_valid_html_and_escape_values(catalog):
    values = [
        templates.home(),
        templates.help_text(),
        templates.settings(Options()),
        templates.image(1, Options(), "<unsafe>&", configuring=True),
        templates.image(1, Options(remove_bg=True), editing=True),
        templates.pack('<Title & "name">', 2, "pack_by_test_bot"),
        templates.published("pack_by_test_bot"),
        templates.published("pack_by_test_bot", added=True),
        templates.notice("Ошибка <x>", "<script>&", "error"),
    ]
    for value in values:
        parser = TelegramHTML()
        parser.feed(value)
        assert not parser.stack
        assert len(parser.emoji_ids) == 1
        assert "<unsafe>" not in value and "<script>" not in value


def test_plain_fallback_has_no_unicode_imitation(monkeypatch):
    monkeypatch.setattr(emoji, "CATALOG", {})
    assert templates.home().startswith("<b>")
    for name, (_, character) in emoji.DEFAULT_CATALOG.items():
        assert emoji.html(name) == ""
        assert character not in templates.notice("Заголовок", "Текст", name)
    assert all(b.icon_custom_emoji_id is None for row in keyboards.home().inline_keyboard for b in row)


def test_keyboards_serialize_bot_api_fields_and_callback_limits(catalog):
    for markup in [
        keyboards.home(),
        keyboards.configure(123),
        keyboards.background(123),
        keyboards.preview(123, True, True),
        keyboards.editor(123, Options()),
        keyboards.cancel(),
    ]:
        payload = markup.model_dump(mode="json", exclude_none=True)
        for row in payload["inline_keyboard"]:
            for button in row:
                assert 1 <= len(button["callback_data"].encode()) <= 64
                assert "<tg-emoji" not in button["text"]
                assert button.get("style") in {None, "success", "danger", "primary"}
                if "icon_custom_emoji_id" in button:
                    assert button["icon_custom_emoji_id"] in {v[0] for v in emoji.DEFAULT_CATALOG.values()}
    assert keyboards.home().inline_keyboard[0][0].style == "primary"
    assert [row[0].style for row in keyboards.configure(1).inline_keyboard] == [
        "success",
        "primary",
        None,
        "danger",
    ]


def test_colors_can_be_disabled(monkeypatch, catalog):
    monkeypatch.setattr(keyboards, "COLORED_BUTTONS", False)
    assert all(b.style is None for row in keyboards.configure(1).inline_keyboard for b in row)
    assert keyboards.configure(1).inline_keyboard[0][0].icon_custom_emoji_id


async def test_default_catalog_revalidated_with_real_api_method(monkeypatch):
    monkeypatch.setattr(emoji, "CATALOG", {})
    bot = SimpleNamespace(
        get_custom_emoji_stickers=AsyncMock(
            return_value=[
                SimpleNamespace(custom_emoji_id=eid, emoji=character)
                for eid, character in emoji.DEFAULT_CATALOG.values()
            ]
        )
    )
    await emoji.initialize(bot)
    assert emoji.CATALOG == emoji.DEFAULT_CATALOG
    assert bot.get_custom_emoji_stickers.call_args.kwargs["custom_emoji_ids"] == [
        entry[0] for entry in emoji.DEFAULT_CATALOG.values()
    ]


async def test_catalog_failure_and_disabled_mode_use_plain_text(monkeypatch):
    monkeypatch.setattr(emoji, "CATALOG", {})
    bot = SimpleNamespace(
        get_custom_emoji_stickers=AsyncMock(
            side_effect=TelegramNetworkError(method=SendMessage(chat_id=1, text="test"), message="offline")
        )
    )
    await emoji.initialize(bot)
    assert not emoji.CATALOG
    await emoji.initialize(bot, enabled=False)
    assert bot.get_custom_emoji_stickers.await_count == 1


async def test_replacement_set_uses_actual_ids_and_omits_missing_roles(monkeypatch):
    monkeypatch.setattr(emoji, "CATALOG", {})
    eid, character = emoji.DEFAULT_CATALOG["success"]
    bot = SimpleNamespace(
        get_sticker_set=AsyncMock(
            return_value=SimpleNamespace(
                sticker_type="custom_emoji", stickers=[SimpleNamespace(custom_emoji_id=eid, emoji=character)]
            )
        )
    )
    await emoji.initialize(bot, set_name="replacement")
    assert emoji.CATALOG == {"success": (eid, character)}


@pytest.mark.parametrize("document", [False, True])
async def test_permission_rejection_retries_without_emoji_and_preserves_styles(catalog, document):
    content = templates.home()
    method = (
        SendDocument(
            chat_id=1, document="file", caption=content, parse_mode="HTML", reply_markup=keyboards.home()
        )
        if document
        else SendMessage(chat_id=1, text=content, parse_mode="HTML", reply_markup=keyboards.home())
    )
    request = AsyncMock(
        side_effect=[TelegramBadRequest(method=method, message="CUSTOM_EMOJI_INVALID"), True, True]
    )
    middleware = VisualFallback()
    assert await middleware(request, None, method)
    plain = request.call_args.args[1]
    assert "tg-emoji" not in (plain.caption if document else plain.text)
    assert plain.reply_markup.inline_keyboard[0][0].style == "primary"
    assert plain.reply_markup.inline_keyboard[0][0].icon_custom_emoji_id is None
    assert "tg-emoji" in (method.caption if document else method.text)  # No mutation of original request.
    assert not emoji.CATALOG
    await middleware(request, None, method)
    assert "tg-emoji" not in (
        request.call_args.args[1].caption if document else request.call_args.args[1].text
    )


@pytest.mark.parametrize("error", [TelegramNetworkError, TelegramBadRequest])
async def test_unrelated_api_errors_are_never_retried(catalog, error):
    method = SendMessage(chat_id=1, text=templates.home())
    request = AsyncMock(side_effect=error(method=method, message="unrelated failure"))
    with pytest.raises(error):
        await VisualFallback()(request, None, method)
    assert request.await_count == 1

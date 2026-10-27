import ast
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import BotCommand, BotCommandScopeChat

from bot.commands import COMMAND_DESCRIPTIONS, register_commands
from config.settings import Settings
from utils.text_encoding import has_mojibake

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = {"start": "Главное меню", "cancel": "Отменить действие", "help": "Помощь"}


@pytest.mark.parametrize("codec", ["cp1251", "latin1"])
def test_detector_rejects_original_encoding_error(codec):
    for text in EXPECTED.values():
        assert has_mojibake(text.encode("utf-8").decode(codec))
        assert not has_mojibake(text)
    assert not has_mojibake("Россия · Сохранить · Размер · 🎨 · Всё готово!")


def test_all_application_strings_are_utf8_without_mojibake():
    errors = []
    for directory in ("bot", "services", "config", "database", "utils"):
        for path in (ROOT / directory).rglob("*.py"):
            source = path.read_text(encoding="utf-8")  # Strict decoding is intentional.
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and has_mojibake(node.value):
                    errors.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert not errors, "Corrupted text: " + ", ".join(errors)


def test_command_payload_and_env_preserve_unicode(tmp_path, monkeypatch):
    assert COMMAND_DESCRIPTIONS == EXPECTED
    payload = [BotCommand(command=name, description=text).model_dump() for name, text in EXPECTED.items()]
    assert json.loads(json.dumps(payload, ensure_ascii=False).encode("utf-8").decode("utf-8")) == payload
    monkeypatch.delenv("CUSTOM_EMOJI_SET_NAME", raising=False)
    env = tmp_path / "bot.env"
    env.write_text("BOT_TOKEN=123:test\nCUSTOM_EMOJI_SET_NAME=Русский текст\n", encoding="utf-8")
    assert Settings(_env_file=env).custom_emoji_set_name == "Русский текст"


def fake_bot(menus=None):
    menus = {} if menus is None else menus

    def key(scope, language_code):
        return (scope.model_dump_json(), language_code)

    async def get(*, scope, language_code):
        return [c.model_copy().as_(api_bot) for c in menus.get(key(scope, language_code), [])]

    async def put(commands, *, scope, language_code):
        menus[key(scope, language_code)] = commands
        return True

    api_bot = object()  # A private binding; no network session or certificate store needed.
    return SimpleNamespace(get_my_commands=AsyncMock(side_effect=get), set_my_commands=AsyncMock(side_effect=put))


async def test_registration_repairs_scoped_languages_preserving_other_commands():
    scope = BotCommandScopeChat(chat_id=123)
    damaged = EXPECTED["start"].encode("utf-8").decode("cp1251")
    menus = {
        (scope.model_dump_json(), "uk"): [
            BotCommand(command="start", description=damaged),
            BotCommand(command="help", description="Довідка"),
            BotCommand(command="extra", description="Дополнительная команда"),
        ]
    }
    bot = fake_bot(menus)
    updated = await register_commands(bot, language_codes=("uk", "ru"), chat_scopes=(scope,))
    assert updated == [("default", ""), ("default", "ru"), ("chat", "uk")]
    for call in bot.set_my_commands.call_args_list[:2]:
        assert {c.command: c.description for c in call.args[0]} == EXPECTED
    repaired = menus[(scope.model_dump_json(), "uk")]
    assert [c.description for c in repaired] == [EXPECTED["start"], "Довідка", "Дополнительная команда"]
    bot.set_my_commands.reset_mock()
    await register_commands(bot, language_codes=("uk",), chat_scopes=(scope,))
    assert bot.set_my_commands.await_count == 2


async def test_registration_fails_if_telegram_does_not_save_commands():
    bot = SimpleNamespace(get_my_commands=AsyncMock(return_value=[]), set_my_commands=AsyncMock(return_value=True))
    with pytest.raises(RuntimeError, match="verification failed"):
        await register_commands(bot)


async def test_registration_rejects_corrupt_descriptions_before_api_call(monkeypatch):
    monkeypatch.setitem(COMMAND_DESCRIPTIONS, "help", EXPECTED["help"].encode("utf-8").decode("cp1251"))
    bot = fake_bot()
    with pytest.raises(ValueError, match="mojibake"):
        await register_commands(bot)
    bot.set_my_commands.assert_not_awaited()
    bot.get_my_commands.assert_not_awaited()

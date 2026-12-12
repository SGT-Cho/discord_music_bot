from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from music_bot import Music
from src.utils.error_handler import ErrorHandler
from src.utils.notifier import Notifier


DETAILS = (
    "HTTP Error 403: gateway.example.invalid:8443 (203.0.113.121:9000) "
    "[2001:db8::cafe]:554 https://media.example.invalid/item?sig=SENSITIVE"
)


def assert_no_addresses(text):
    for pattern in ("203.0.113", "2001:db8", "example.invalid", "8443", "https://", "SENSITIVE"):
        assert pattern not in text


@pytest.mark.parametrize("deferred", [True, False])
async def test_application_failure_only_exposes_status_code(deferred):
    response = SimpleNamespace(is_done=lambda: deferred, send_message=AsyncMock())
    interaction = SimpleNamespace(response=response, followup=AsyncMock())
    error = discord.HTTPException(SimpleNamespace(status=403, reason="Forbidden"), DETAILS)
    await ErrorHandler.handle_app_command_error(interaction, error)
    send = interaction.followup.send if deferred else response.send_message
    text = send.await_args.args[0]
    assert "403" in text
    assert_no_addresses(text)


async def test_voice_failures_do_not_repeat_exceptions_or_channel_names():
    player = Music(Mock())
    channel = SimpleNamespace(connect=AsyncMock(side_effect=OSError(DETAILS)), name=DETAILS)
    interaction = SimpleNamespace(
        user=SimpleNamespace(voice=SimpleNamespace(channel=channel)), guild=SimpleNamespace(voice_client=None),
        response=AsyncMock(), followup=AsyncMock(), edit_original_response=AsyncMock(),
    )
    assert not await player.join_logic(interaction)
    assert_no_addresses(interaction.edit_original_response.await_args.kwargs["content"])
    await Music.join.callback(player, interaction)
    assert_no_addresses(interaction.followup.send.await_args.args[0])


async def test_channel_and_operational_errors_hide_context_and_network_addresses(monkeypatch):
    monkeypatch.setenv("OPS_CHANNEL_ID", "42")
    channel = SimpleNamespace(send=AsyncMock())
    notifier = Notifier(SimpleNamespace(get_channel=lambda _: channel))
    assert await notifier.notify_user(channel, guild_id=1, kind="track_failed", message=DETAILS)
    assert_no_addresses(channel.send.await_args.kwargs["embed"].description)
    assert await notifier.notify_ops_exception(
        kind="cache_failed", title=DETAILS, context=DETAILS, error=RuntimeError(DETAILS),
    )
    embed = channel.send.await_args.kwargs["embed"]
    assert_no_addresses(embed.title)
    assert_no_addresses(embed.description)
    assert "403" in embed.description

import discord
from discord import app_commands
import logging

from src.i18n import t
from .redaction import error_summary, redact_input

logger = logging.getLogger(__name__)

class ErrorHandler:
    @staticmethod
    async def handle_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
        """Slash command error handler"""
        
        if isinstance(error, app_commands.CommandOnCooldown):
            await interaction.response.send_message(
                t("err_cooldown", retry_after=f"{error.retry_after:.1f}"),
                ephemeral=True
            )

        elif isinstance(error, app_commands.MissingPermissions):
            await interaction.response.send_message(
                t("err_missing_perms"),
                ephemeral=True
            )

        elif isinstance(error, app_commands.BotMissingPermissions):
            missing = ", ".join(error.missing_permissions)
            await interaction.response.send_message(
                t("err_bot_missing_perms", permissions=missing),
                ephemeral=True
            )

        elif isinstance(error, app_commands.CommandNotFound):
            await interaction.response.send_message(
                t("err_unknown_command"),
                ephemeral=True
            )
        
        else:
            logger.error("Command failed (%s): %s", type(error).__name__, redact_input(error))

            # Provide a specific message depending on the error type
            error = getattr(error, "original", error)

            if isinstance(error, discord.HTTPException):
                error_str = str(error)
                # Detect embed-related errors
                if "embed" in error_str.lower() and "256" in error_str:
                    error_message = t("err_embed_title_too_long")
                elif "embed" in error_str.lower():
                    error_message = t("err_embed_format")
                else:
                    error_message = t("err_discord_api", status=error.status)
            else:
                error_message = t("err_command_failed", error_type=error_summary(error))

            if interaction.response.is_done():
                await interaction.followup.send(error_message, ephemeral=True)
            else:
                await interaction.response.send_message(error_message, ephemeral=True)

    @staticmethod
    async def handle_voice_error(ctx, error):
        """Voice-related error handler"""
        
        if isinstance(error, discord.ClientException):
            return t("err_voice_already_connected")

        elif isinstance(error, discord.opus.OpusNotLoaded):
            return t("err_opus_not_loaded")

        else:
            logger.error("Voice error: %s", redact_input(error))
            return t("err_voice_generic")

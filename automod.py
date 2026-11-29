"""Copyright (C) 2021-2025 Katelynn Cadwallader.

This file is part of Kuma Kuma Bear, a Discord Bot.

Kuma Kuma Bear is free software; you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation; either version 3, or (at your option)
any later version.

Kuma Kuma Bear is distributed in the hope that it will be useful, but WITHOUT
ANY WARRANTY; without even the implied warranty of MERCHANTABILITY
or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU General Public
License for more details.

You should have received a copy of the GNU General Public License
along with Kuma Kuma Bear; see the file COPYING.  If not, write to the Free
Software Foundation, 51 Franklin Street - Fifth Floor, Boston, MA
02110-1301, USA.

"""

from __future__ import annotations

import datetime
import logging
import sqlite3
from typing import TYPE_CHECKING, Optional

import discord
from discord import app_commands
from discord.ext import commands

from utils import KumaCog as Cog

if TYPE_CHECKING:
    from sqlite3 import Row

    from kuma_kuma import Kuma_Kuma

LOGGER: logging.Logger = logging.getLogger(__name__)

# How long a member is considered "new" after joining the guild.
NEW_MEMBER_THRESHOLD: datetime.timedelta = datetime.timedelta(days=7)

AUTOMOD_SETUP_SQL: str = """
CREATE TABLE IF NOT EXISTS automod_rules (
    id INTEGER PRIMARY KEY NOT NULL,
    guildid INTEGER NOT NULL,
    ruleid INTEGER NOT NULL UNIQUE)
"""


class AutoMod(Cog):
    """Houses AutoModeration commands and interactions.

    ### Mention Spam Guard:
    - Mention spam protection using Discord's native AutoMod with custom escalation.

    Creates a native `mention_spam` AutoMod rule that blocks offending messages before they're posted.
    When that rule fires, the `on_automod_action` listener kicks the member if they joined
    within `NEW_MEMBER_THRESHOLD`. An established member only has the message blocked.
    """

    def __init__(self, bot: Kuma_Kuma) -> None:
        super().__init__(bot=bot)
        # In-memory cache of the rule IDs we created, backed by the `automod_rules` table.
        # A rule can be renamed when it's created, so the listener matches on these IDs. Filled from the database in `cog_load`.
        self.tracked_rule_ids: set[int] = set()

    async def cog_load(self) -> None:
        """Ensures the `automod_rules` table exists and warms the tracked-rule cache."""
        async with self.bot.pool.acquire() as conn:
            await conn.execute(AUTOMOD_SETUP_SQL)
            rows: list[Row] = await conn.fetchall("""SELECT ruleid FROM automod_rules""")
        self.tracked_rule_ids = {row["ruleid"] for row in rows}
        LOGGER.info(
            "<%s.%s> | Loaded our tracked AutoMod rules | Count: %s",
            __class__.__name__,
            "cog_load",
            len(self.tracked_rule_ids),
        )

    async def _track_rule(self, guild_id: int, rule_id: int) -> bool:
        """Persists a created AutoMod rule ID and adds it to the in-memory cache.

        The rule is cached even when the insert fails, so it still escalates until the next restart.

        Returns
        -------
        :class:`bool`
            True if the rule ID was saved to the database, False if only the cache has it.

        """
        self.tracked_rule_ids.add(rule_id)
        try:
            async with self.bot.pool.acquire() as conn:
                await conn.execute(
                    """INSERT OR IGNORE INTO automod_rules(guildid, ruleid) VALUES(?, ?)""",
                    guild_id,
                    rule_id,
                )
        except sqlite3.DatabaseError:
            LOGGER.exception(
                "<%s.%s> | Failed to save an AutoMod rule | Rule ID: %s | Guild ID: %s",
                __class__.__name__,
                "_track_rule",
                rule_id,
                guild_id,
            )
            return False
        return True

    async def _untrack_rule(self, rule_id: int) -> None:
        """Removes a persisted AutoMod rule ID and evicts it from the in-memory cache."""
        try:
            async with self.bot.pool.acquire() as conn:
                await conn.execute("""DELETE FROM automod_rules WHERE ruleid = ?""", rule_id)
        except sqlite3.DatabaseError:
            LOGGER.exception(
                "<%s.%s> | Failed to remove an AutoMod rule from the database | Rule ID: %s",
                __class__.__name__,
                "_untrack_rule",
                rule_id,
            )
        self.tracked_rule_ids.discard(rule_id)

    def _is_new_member(self, member: discord.Member) -> bool:
        """Returns True if the member joined within `NEW_MEMBER_THRESHOLD`."""
        if member.joined_at is not None:
            return discord.utils.utcnow() - member.joined_at < NEW_MEMBER_THRESHOLD
        return False

    @commands.Cog.listener("on_automod_rule_delete")
    async def on_rule_delete(self, rule: discord.AutoModRule) -> None:
        """Stops tracking one of our rules when it gets deleted from Discord's server settings."""
        if rule.id in self.tracked_rule_ids:
            await self._untrack_rule(rule_id=rule.id)

    @commands.Cog.listener("on_automod_action")
    async def on_mention_spam(self, execution: discord.AutoModAction) -> None:
        """Kicks a new member when one of our mention_spam rules fires on them."""
        if execution.rule_trigger_type is not discord.AutoModRuleTriggerType.mention_spam:
            return

        # Discord sends one event per action on the rule, so with an alert channel set we only act on the block.
        if execution.action.type is not discord.AutoModRuleActionType.block_message:
            return

        # Only escalate for rules we created, matched by ID because a rule may have been renamed.
        if execution.rule_id not in self.tracked_rule_ids:
            return

        guild: discord.Guild = execution.guild
        member: Optional[discord.Member] = execution.member or guild.get_member(execution.user_id)
        if member is None:
            try:
                member = await guild.fetch_member(execution.user_id)
            except discord.NotFound:
                return
            except discord.HTTPException:
                LOGGER.exception(
                    "<%s.%s> | Failed to fetch a member | Member ID: %s | Guild ID: %s",
                    __class__.__name__,
                    "on_mention_spam",
                    execution.user_id,
                    guild.id,
                )
                return

        if member.guild_permissions.administrator or member.id in self.bot.owner_ids:
            return

        content_preview: str = (
            (execution.content[:100] + "...") if execution.content and len(execution.content) > 100 else (execution.content or "N/A")
        )

        if self._is_new_member(member):
            try:
                await member.kick(reason=f"Mention spam from new member (AutoMod escalation) | Content: {content_preview}")
                LOGGER.info(
                    "<%s.%s> | Kicked a new member for mention spam | Member: %s | Member ID: %s | Guild ID: %s",
                    __class__.__name__,
                    "on_mention_spam",
                    member,
                    member.id,
                    guild.id,
                )
            except discord.Forbidden:
                LOGGER.warning(
                    "<%s.%s> | Missing permissions to kick a member | Member: %s | Member ID: %s | Guild ID: %s",
                    __class__.__name__,
                    "on_mention_spam",
                    member,
                    member.id,
                    guild.id,
                )
            except discord.HTTPException:
                LOGGER.exception(
                    "<%s.%s> | Failed to kick a member | Member: %s | Member ID: %s | Guild ID: %s",
                    __class__.__name__,
                    "on_mention_spam",
                    member,
                    member.id,
                    guild.id,
                )

    mention_spam = app_commands.Group(
        name="mention_spam",
        description="Manage the mention spam AutoMod rule.",
        default_permissions=discord.Permissions(administrator=True),
    )

    @mention_spam.command(name="create", description="Create a Discord AutoMod mention-spam rule for this server.")
    @app_commands.describe(
        rule_name="The name shown for the rule in Server Settings.",
        mention_limit="Max role/user mentions allowed per message before triggering.",
        alert_channel="Channel to send alert messages to.",
    )
    async def create_mention_rule(
        self,
        interaction: discord.Interaction,
        rule_name: str,
        mention_limit: app_commands.Range[int, 1, 50] = 5,
        alert_channel: Optional[discord.TextChannel] = None,
    ) -> None:
        """Creates a native Discord AutoMod rule that blocks messages exceeding the mention limit.

        The rule blocks the message, and sends an alert when `alert_channel` is given.
        The `on_automod_action` listener kicks new members.
        """
        if interaction.guild is None:
            await interaction.response.send_message(
                content=f"This command must be used in a server. {self.emoji_table.kuma_hmm}",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        # Discord only allows one mention spam rule per server, so check for an existing one first.
        try:
            rules: list[discord.AutoModRule] = await interaction.guild.fetch_automod_rules()
        except discord.Forbidden:
            await interaction.followup.send(
                content=f"I don't have permission to view AutoMod rules. {self.emoji_table.kuma_crying}",
                ephemeral=True,
            )
            return
        except discord.HTTPException as e:
            await interaction.followup.send(
                content=f"Failed to fetch the AutoMod rules. {self.emoji_table.kuma_sad}\n> {e}",
                ephemeral=True,
            )
            return

        for automod_rule in rules:
            if automod_rule.trigger.type is discord.AutoModRuleTriggerType.mention_spam:
                await interaction.followup.send(
                    content=(
                        f"This server already has a mention spam rule, **{automod_rule.name}**, and Discord only allows one. "
                        f"Delete it in Server Settings, or with `/mention_spam delete` if I created it. {self.emoji_table.kuma_hmm}"
                    ),
                    ephemeral=True,
                )
                return

        trigger: discord.AutoModTrigger = discord.AutoModTrigger(
            type=discord.AutoModRuleTriggerType.mention_spam,
            mention_limit=mention_limit,
            mention_raid_protection=True,
        )

        actions: list[discord.AutoModRuleAction] = [
            discord.AutoModRuleAction(type=discord.AutoModRuleActionType.block_message),
        ]
        if alert_channel is not None:
            actions.append(
                discord.AutoModRuleAction(
                    type=discord.AutoModRuleActionType.send_alert_message,
                    channel_id=alert_channel.id,
                ),
            )

        try:
            rule: discord.AutoModRule = await interaction.guild.create_automod_rule(
                name=rule_name,
                event_type=discord.AutoModRuleEventType.message_send,
                trigger=trigger,
                actions=actions,
                enabled=True,
                reason=f"Created by {interaction.user} via /mention_spam create",
            )
        except discord.Forbidden:
            await interaction.followup.send(
                content=f"I don't have permission to create **AutoMod** rules. {self.emoji_table.kuma_crying}",
                ephemeral=True,
            )
            return
        except discord.HTTPException as e:
            await interaction.followup.send(
                content=f"Failed to create the rule. {self.emoji_table.kuma_sad}\n> {e}",
                ephemeral=True,
            )
            return

        # Track the rule so the listener knows this is one of ours when it fires.
        saved: bool = await self._track_rule(guild_id=interaction.guild.id, rule_id=rule.id)

        content: str = (
            f"Created AutoMod rule **{rule.name}** (ID: `{rule.id}`). {self.emoji_table.kuma_star_eye}\n"
            f"> Mention limit: **{mention_limit}** per message\n"
            f"> Raid protection: **enabled**\n"
            f"> Escalation: members who joined in the last **{NEW_MEMBER_THRESHOLD.days} days** are **kicked**"
        )
        if saved is False:
            content += (
                f"\n\nI couldn't save the rule, so the kicks stop after my next restart. "
                f"Delete it and create it again. {self.emoji_table.kuma_crying}"
            )
        await interaction.followup.send(content=content, ephemeral=True)

    async def autocomplete_automod_rules(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        """Populates the rule parameter with the AutoMod rules we created on the server."""
        if interaction.guild is None:
            return []
        try:
            rules: list[discord.AutoModRule] = await interaction.guild.fetch_automod_rules()
        except (discord.Forbidden, discord.HTTPException):
            return []
        return [
            app_commands.Choice(name=f"{rule.name} ({rule.trigger.type.name})"[:100], value=str(rule.id))
            for rule in rules
            if rule.id in self.tracked_rule_ids and (current.lower() in rule.name.lower() or current in str(rule.id))
        ][:25]

    @mention_spam.command(name="delete", description="Delete a mention spam rule created with /mention_spam create.")
    @app_commands.describe(rule="The mention spam rule to delete.")
    @app_commands.autocomplete(rule=autocomplete_automod_rules)
    async def delete_mention_rule(self, interaction: discord.Interaction, rule: str) -> None:
        """Deletes a mention spam rule we created and stops tracking it."""
        if interaction.guild is None:
            await interaction.response.send_message(
                content=f"This command must be used in a server. {self.emoji_table.kuma_hmm}",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        try:
            rules: list[discord.AutoModRule] = await interaction.guild.fetch_automod_rules()
        except discord.Forbidden:
            await interaction.followup.send(
                content=f"I don't have permission to view AutoMod rules. {self.emoji_table.kuma_crying}",
                ephemeral=True,
            )
            return
        except discord.HTTPException as e:
            await interaction.followup.send(
                content=f"Failed to fetch the AutoMod rules. {self.emoji_table.kuma_sad}\n> {e}",
                ephemeral=True,
            )
            return

        target: Optional[discord.AutoModRule] = None
        for automod_rule in rules:
            # Only rules we created, so this can't delete a rule set up in Server Settings.
            if str(automod_rule.id) == rule and automod_rule.id in self.tracked_rule_ids:
                target = automod_rule
                break

        if target is None:
            await interaction.followup.send(
                content=f"Couldn't find a mention spam rule I created with that ID. {self.emoji_table.kuma_shrug}",
                ephemeral=True,
            )
            return

        try:
            await target.delete(reason=f"Deleted by {interaction.user} via /mention_spam delete")
        except (discord.Forbidden, discord.HTTPException) as e:
            await interaction.followup.send(
                content=f"Failed to delete **{target.name}**. {self.emoji_table.kuma_sad}\n> {e}",
                ephemeral=True,
            )
            return

        await self._untrack_rule(rule_id=target.id)

        await interaction.followup.send(
            content=f"Deleted AutoMod rule **{target.name}**. {self.emoji_table.kuma_chuckle}",
            ephemeral=True,
        )


async def setup(bot: Kuma_Kuma) -> None:  # noqa: D103
    await bot.add_cog(AutoMod(bot=bot))

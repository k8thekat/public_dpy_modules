"""Copyright (C) 2021-2022 Katelynn Cadwallader.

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

import asyncio
import logging
import re
import time
from configparser import ConfigParser
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, Optional, Union

import discord
from ampapi import (
    ActionResult,
    AMPAPIError,
    AnalyticsSummary,
    AnalyticsTopPlayers,
    APIParams,
    Bridge,
    ConsoleEntries,
    Controller,
    Instance,
    Metrics,
    MinecraftInstance,
    Role,
    Status,
)
from discord import app_commands
from discord.ext import commands, tasks

from kuma_kuma import Kuma_Kuma
from utils import KumaCog as Cog, KumaEmbed  # need to replace with your own Cog class

if TYPE_CHECKING:
    from pathlib import Path

    from ampapi._types import AnalyticsSummaryResponse, StatusResponse
    from ampapi.instance import InstanceTypeAliases
    from discord.guild import GuildChannel

    from kuma_kuma import Kuma_Kuma
    from utils import KumaContext as Context

BOT_NAME = "Kuma Kuma"


class WhitelistActions(Enum):
    add = "add"
    remove = "remove"
    on = "on"
    off = "off"
    list = "list"


# One row per Discord user and the AMP Instance they can use.
ACCESS_SETUP_SQL = """
CREATE TABLE IF NOT EXISTS gatekeeper_access (
    user_id INTEGER NOT NULL,
    instance_id TEXT NOT NULL,
    PRIMARY KEY (user_id, instance_id))
"""
# Could possibly store the Guild ID in the future for public usage.
# Instance.friendly_name = Channel ID
SERVER_CHANNELS: dict[str, int] = {
    "6f567df4-d1b4-4758-bfe6-529fb3bc2ff9": 1364276004285317120,
}
# class MetricsEmbed(discord.Embed):
#     def __init__(self, title: str, description: str, data: Any) -> None:
#         color: discord.Color = discord.Color.blurple()

#         super().__init__(color=color, title=title, description="", timestamp=discord.utils.utcnow())
LOGGER = logging.getLogger()


async def _is_owner(interaction: discord.Interaction[Kuma_Kuma]) -> bool:
    return await interaction.client.is_owner(interaction.user)


class Gatekeeper(Cog):
    """Drives CubeCoders AMP game servers from Discord, via the `ampapi` library.

    The successor to GatekeeperV2, as a cog of Kuma Kuma. The AMP Controller (`ADS`) holds the game server
    Instances, and `ampapi` wraps its HTTP API. The cog gives a guild control of those Instances without
    handing out the AMP panel.

    What it does today:

    - **Instance control.** Start, stop, restart and update an Instance's application from Discord.
    - **Instance info.** The state, players, CPU, memory and disk use of an Instance.
    - **Whitelisting.** Add or remove a player on a Minecraft server without touching its config.
    - **Console access.** Send a command to an Instance's console.
    - **AMP roles.** Duplicate an existing AMP role as the basis for a new one.

    The live status channels and the chat bridge are written, and are turned off in :meth:`cog_load`.

    GatekeeperV2 also tied Instance permissions to Discord roles, and had display banners, donator perks and
    server metadata. The commands here are the part ported so far.

    .. note::
        - A bot owner can use every command on every Instance.
        - Anyone else can use `whitelist`, `console_message`, `instance_app_control` and `instance_info` only on
          the Instances a bot owner gave them with `/gatekeeper access add`.
        - `duplicate_role` and `/gatekeeper access` are for bot owners only.

    .. note::
        The cog loads while AMP is down. The commands answer that AMP isn't reachable until the
        :meth:`update_server_list` loop has the Instance list.

    """

    ADS: Controller
    servers_chat_dict: dict[str, GuildChannel]
    connected: bool
    # Discord User ID = {Instance IDs}, from the `gatekeeper_access` table.
    access: dict[int, set[str]]
    _role_cache: list[Role]
    _role_cache_time: float

    # Server Status Emojis
    stopped_emoji = "\U0001f6d1"  # Octagonal Sign
    running_emoji: str = "\U00002705"  # WHITE HEAVY CHECK MARK

    def __init__(self, bot: Kuma_Kuma) -> None:
        super().__init__(bot=bot)
        self.connected = False
        self.access = {}
        self._role_cache = []
        self._role_cache_time = 0.0

    @property
    def servers(self) -> set[InstanceTypeAliases]:
        return self.ADS.instances

    async def cog_load(self) -> None:
        async with self.bot.pool.acquire() as conn:
            await conn.execute(ACCESS_SETUP_SQL)
            rows = await conn.fetchall("""SELECT user_id, instance_id FROM gatekeeper_access""")
        for row in rows:
            self.access.setdefault(row["user_id"], set()).add(row["instance_id"])
        LOGGER.info("<%s.%s> | Loaded the access table. | Users: %s", __class__.__name__, "cog_load", len(self.access))

        self.ADS = Controller(bridge=self.ini_load())

        self.servers_chat_dict = {}

        # The loop gets the first Instance list. The cog still loads while AMP is down.
        if self.update_server_list.is_running() is False:
            LOGGER.info(
                "Starting Gatekeeper.update_server_list task, running every %s minutes. | Reconnect: %s",
                self.update_server_list.minutes,
                self.update_server_list.reconnect,
            )
            self.update_server_list.start()
            self.bot.task_loops.append(self.update_server_list)

        # if self.server_status_via_channels.is_running() == False:
        #     LOGGER.info(
        #         "Starting Gatekeeper.server_status_via_channels task, running every %s minutes. | Reconnect: %s",
        #         self.server_status_via_channels.minutes,
        #         self.server_status_via_channels.reconnect,
        #     )
        #     self.server_status_via_channels.start()
        #     self.bot.task_loops.append(self.server_status_via_channels)

        # if self.server_chat_via_channels.is_running() == False:
        #     LOGGER.info(
        #         "Starting Gatekeeper.server_chat_via_channels task, running every %s minutes. | Reconnect: %s",
        #         self.server_chat_via_channels.minutes,
        #         self.server_chat_via_channels.reconnect,
        #     )
        #     self.server_chat_via_channels.start()
        #     self.bot.task_loops.append(self.server_chat_via_channels)

    async def cog_unload(self) -> None:
        """Stops our task loops and un-registers them, so a reload does not stack duplicates in `bot.task_loops`.

        A reloaded cog is a new object, so `is_running()` is False on its fresh `Loop` and `cog_load` starts and
        appends again - the previous entry stays in the list forever unless it is removed here.

        The two channel loops are named even though `cog_load` currently leaves them commented out; both guards
        are False for a loop that never started, so un-commenting them up there needs no change down here.
        """
        for loop in (self.update_server_list, self.server_status_via_channels, self.server_chat_via_channels):
            if loop.is_running():
                loop.cancel()
            if loop in self.bot.task_loops:
                self.bot.task_loops.remove(loop)

    def ini_load(self) -> Bridge:
        """Parse the local ini file to load AMP login information."""
        file: Path = self.bot.local_ini
        if file.is_file():
            settings = ConfigParser(converters={"list": lambda setting: [value.strip() for value in setting.split(",")]})
            settings.read(filenames=file)
            # login creds
            url: Optional[str] = settings.get(section="AMP", option="url", fallback=None)
            user: Optional[str] = settings.get(section="AMP", option="user", fallback=None)
            password: Optional[str] = settings.get(section="AMP", option="password", fallback=None)
            token: Optional[str] = settings.get(section="AMP", option="token", fallback=None)
            LOGGER.debug(("Gatekeeper Creds. | Url: %s | User: %s | 2FA: %s | Path: %s"), url, user, bool(token), file.as_posix())
            if url is None or user is None or password is None:
                # We name the missing options and never their values.
                missing: str = ", ".join(name for name, value in (("url", url), ("user", user), ("password", password)) if value is None)
                msg = f"Gatekeeper failed to load credentials. | Missing: {missing} | Path: {file.as_posix()}"
                raise ValueError(msg)
            # The token is optional. A login without a token skips 2FA.
            return Bridge(
                api_params=APIParams(url=url, user=user, password=password, token=token or "", use_2fa=bool(token)),
                singleton=False,
                session=self.bot.session,
            )
        msg = f"Gatekeeper failed to load credentials from path: {file.as_posix()}"
        raise ValueError(msg)

    @staticmethod
    def _matches(query: str, *fields: str) -> bool:
        needle: str = query.lower()
        return any(needle in field.lower() for field in fields if field)

    async def has_access(self, user: discord.abc.User, instance_id: str) -> bool:
        """Check if a Discord user can use the Instance commands on an AMP Instance.

        Parameters
        ----------
        user : :class:`discord.abc.User`
            The Discord user to check.
        instance_id : :class:`str`
            The ID of the AMP Instance.

        Returns
        -------
        :class:`bool`
            If the Discord user is a bot owner or has access to the AMP Instance.

        """
        if await self.bot.is_owner(user):
            return True
        return instance_id in self.access.get(user.id, set())

    async def fetch_instance(self, context: Context, server: str) -> Optional[InstanceTypeAliases]:
        """Get the AMP Instance a command acts on, once the command's author is cleared to use it.

        Each refusal is answered here. The command stops when this returns None.

        - The `NONE` autocomplete choice and an Instance the author has no access to are refused without an AMP call.
        - The Instance comes from the list :meth:`update_server_list` keeps. AMP is asked for the Instance's current
          status before the Instance is returned.

        Parameters
        ----------
        context : :class:`Context`
            The context of the command.
        server : :class:`str`
            The AMP Instance ID the command was given.

        Returns
        -------
        Optional[:class:`InstanceTypeAliases`]
            The refreshed AMP Instance, or None once a refusal was sent.

        """
        if server == "NONE":
            await context.send(
                content=f"{self.emoji_table.kuma_uwu}",
                ephemeral=True,
                delete_after=self.message_timeout,
            )
            return None

        if await self.has_access(user=context.author, instance_id=server) is False:
            LOGGER.warning(
                "<%s.%s> | Refused | User: %s | Instance ID: %s | Command: %s",
                __class__.__name__,
                "fetch_instance",
                context.author.id,
                server,
                context.command,
            )
            await context.send(
                content=f"Yea, you know this doesn't belong to you.. {self.emoji_table.kuma_pout}",
                ephemeral=True,
                delete_after=self.message_timeout,
            )
            return None

        if self.connected is False:
            await context.send(
                content=f"AMP isn't reachable right now, try again in a minute. {self.emoji_table.kuma_sad}",
                ephemeral=True,
                delete_after=self.message_timeout,
            )
            return None

        instance: Optional[InstanceTypeAliases] = None
        for entry in self.servers:
            if entry.instance_id == server:
                instance = entry
                break

        if instance is None:
            await context.send(
                content=f"Failed to get instance by ID: `{server}` {self.emoji_table.kuma_sad}",
                ephemeral=True,
                delete_after=self.message_timeout,
            )
            return None

        try:
            await instance.get_instance_status()
        except AMPAPIError as e:
            LOGGER.error(  # noqa: TRY400
                "<%s.%s> | Failed to refresh the Instance. | Instance: %s | Error: %s",
                __class__.__name__,
                "fetch_instance",
                instance.friendly_name,
                e,
            )
            await context.send(
                content=f"Failed to get the status of **{instance.friendly_name}**. {self.emoji_table.kuma_sad}",
                ephemeral=True,
                delete_after=self.message_timeout,
            )
            return None
        return instance

    async def autocomp_server_list(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        server_choices: list[app_commands.Choice[str]] = [
            app_commands.Choice(name=entry.friendly_name, value=entry.instance_id)
            for entry in sorted(self.servers, key=lambda instance: instance.friendly_name.lower())
        ]
        if await self.bot.is_owner(interaction.user):
            return [entry for entry in server_choices if self._matches(current, entry.name, entry.value)][:25]

        temp: Optional[set[str]] = self.access.get(interaction.user.id)
        if temp is None:
            return [app_commands.Choice(name="No Access - GTFO", value="NONE")]
        # This should limit the server options to those that the user should only have access to via the access table.
        priv_servers: list[app_commands.Choice[str]] = [entry for entry in server_choices if entry.value in temp]
        return [entry for entry in priv_servers if self._matches(current, entry.name, entry.value)][:25]

    async def autocomp_role_list(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        # The AMP roles are only shown to bot owners, same as the command.
        if await self.bot.is_owner(interaction.user) is False:
            return []

        # We keep the roles for a minute instead of calling AMP on each keystroke.
        if time.monotonic() - self._role_cache_time > 60:
            try:
                roles: Union[list[Role], list[Any]] = await self.ADS.get_role_data(format_data=True)
            except AMPAPIError:
                return [app_commands.Choice(name="Failed Lookup", value="NONE")]
            self._role_cache = [role for role in roles if isinstance(role, Role)]
            self._role_cache_time = time.monotonic()

        # Discord caps an autocomplete response at 25; AMP hands back every role it has.
        return [
            app_commands.Choice(name=role.name, value=role.id) for role in self._role_cache if self._matches(current, role.name, role.id)
        ][:25]

    @tasks.loop(minutes=1, reconnect=True)
    async def update_server_list(self) -> None:
        known_ids: set[str] = {server.instance_id for server in self.servers}
        try:
            # The Controller updates `ADS.instances` in place.
            await self.ADS.get_instances(format_data=True)
        # Any exception we let through would stop this loop for good.
        except Exception:
            # We only log the first failure of an AMP outage.
            if self.connected is True or self.update_server_list.current_loop == 0:
                LOGGER.exception("<%s.%s> | Failed to retrieve AMP Instances.", __class__.__name__, "update_server_list")
            self.connected = False
            return

        self.connected = True
        if known_ids != {server.instance_id for server in self.servers}:
            LOGGER.info("Updated our list of available AMP Instances. | Num of Instances: %s", len(self.servers))

    @tasks.loop(minutes=3, reconnect=True)
    async def server_status_via_channels(self) -> Any:
        if self.bot.is_ready() is False:
            LOGGER.debug("Kuma Kuma bear is not ready, restarting the Gatekeeper.server_status_via_channels task in %s seconds.", 5)
            await asyncio.sleep(5)
            self.server_status_via_channels.restart()
            return

        neko_guild: Optional[discord.Guild] = await self.get_guild()
        if neko_guild is None:
            LOGGER.error("Failed to retrieve the Discord Guild inside <Gatekeeper.server_status_via_channels>.")
            return

        # We go through all the AMP Instances and see if we have any channels set; then update them.
        for instance in self.servers:
            chan_id: Optional[int] = SERVER_CHANNELS.get(instance.instance_id)
            if chan_id is None:
                # This isn't really an error or warning worthy as we have hard coded the dict.
                LOGGER.debug("Failed to find a Channel ID for Instance: %s", instance.friendly_name)
                continue

            guild_channel: Optional[GuildChannel] = neko_guild.get_channel(chan_id)
            if guild_channel is None:
                LOGGER.warning("Failed to retrieve Guild Channel ID: %s for Instance: %s", chan_id, instance.friendly_name)
                continue

            if guild_channel.permissions_for(neko_guild.me).manage_channels is False:
                LOGGER.warning(
                    "Unable to manage the Guild Channel: %s, we do not have the `manage_channels` permission.",
                    guild_channel,
                )
                continue

            # Now lets get updated Instance information so we can update the channel better.
            try:
                await instance.get_application_status(format_data=True)
            except (AMPAPIError, ConnectionError) as e:
                LOGGER.error(  # noqa: TRY400
                    "<Instance.get_application_stats()> returned an Error.| Instance: %s | Error: %s",
                    instance.friendly_name,
                    e,
                )
                return

            state_emoji: str = self.running_emoji if instance.running else self.stopped_emoji
            players: int = (
                instance.metrics.active_users.raw_value if instance.metrics is not None and instance.metrics.active_users is not None else 0
            )
            res: GuildChannel = await guild_channel.edit(name=f"{state_emoji}-atm10︱users-{players}")

            # Add the Guild Channel to our Dict for easier usage on updating Discord Chat.
            self.servers_chat_dict[instance.friendly_name] = res

    @tasks.loop(seconds=30, reconnect=True)
    async def server_chat_via_channels(self) -> Any:
        if self.bot.is_ready() is False:
            LOGGER.debug("Kuma Kuma bear is not ready, restarting the Gatekeeper.server_chat_via_channels task in %s seconds.", 5)
            await asyncio.sleep(5)
            self.server_chat_via_channels.restart()
            return

        neko_guild: discord.Guild | None = await self.get_guild()
        if neko_guild is None:
            LOGGER.error("Failed to retrieve the Discord Guild inside <Gatekeeper.server_chat_via_channels()>.")
            return

        for instance in self.servers:
            # Let's first attempt to get updated information about the AMPInstance.
            try:
                amp_instance: Instance = await instance.get_instance_status()
            # Any AMP API issues fall into this except.
            except AMPAPIError as e:
                LOGGER.error(  # noqa: TRY400
                    "Failed to retrieve <Instance.get_instance_status()> for Instance %s. | Error: %s",
                    instance.friendly_name,
                    e,
                )
                continue

            if amp_instance.running is False:
                LOGGER.warning("The Instance: %s is not Running, unable to get console updates.", amp_instance.friendly_name)
                continue
            try:
                await amp_instance.get_updates(format_data=True)
            except (AMPAPIError, ConnectionError) as e:
                LOGGER.error(  # noqa: TRY400
                    "Failed to retrieve <Instance.get_updates()> for Instance %s. | Error: %s",
                    amp_instance.friendly_name,
                    e,
                )
                continue

            chan_id: Optional[int] = SERVER_CHANNELS.get(instance.instance_id)
            if chan_id is None:
                # This isn't really an error or warning worthy as we have hard coded the dict.
                LOGGER.debug("Failed to find a Channel ID for Instance: %s", instance.friendly_name)
                continue

            guild_channel: Optional[GuildChannel] = neko_guild.get_channel(chan_id)
            if guild_channel is None:
                LOGGER.warning("Failed to retrieve Guild Channel ID: %s for Instance: %s", chan_id, instance.friendly_name)
                continue

            if guild_channel.permissions_for(neko_guild.me).send_messages is False:
                LOGGER.warning("Unable to manage the Guild Channel: %s, we do not have the `send_messages` permission.", guild_channel)
                continue

            # Now let's send our Console messages to the channel.
            if isinstance(guild_channel, discord.TextChannel):
                # ? Suggestion
                # Need to create a function to take the entries and join on Newline/etc and
                # check line length does not exceed 2k per channel send.
                for message in amp_instance.console_entries:
                    if isinstance(message, ConsoleEntries) and message.type.lower() == "chat":
                        # This is to prevent Rate limiting in a hacky way atm.
                        await asyncio.sleep(0.15)
                        await guild_channel.send(content=message.contents)

    @commands.hybrid_command(name="whitelist", help="Whitelist a user to the server.", aliases=["wl"])
    @app_commands.autocomplete(server=autocomp_server_list)
    async def whitelist_server(
        self,
        context: Context,
        server: str,
        action: WhitelistActions = WhitelistActions.add,
        name: Optional[str] = None,
    ) -> Optional[discord.Message]:
        await context.typing(ephemeral=True)

        # `on`, `off` and `list` take no name.
        command: str = f"/whitelist {action.value}"
        if action in (WhitelistActions.add, WhitelistActions.remove):
            # The name goes into a console command. We only send a valid Minecraft name, a leading `.` is a Bedrock player.
            if name is None or re.fullmatch(pattern=r"\.?[A-Za-z0-9_]{3,16}", string=name) is None:
                return await context.send(
                    content=f"That isn't a valid Minecraft name. {self.emoji_table.kuma_hmm}",
                    ephemeral=True,
                    delete_after=self.message_timeout,
                )
            command += f" {name}"

        instance: Optional[InstanceTypeAliases] = await self.fetch_instance(context=context, server=server)
        if instance is None:
            return None

        # TODO(@k8thekat): - The app_state check may cause problems in the future. Need to test.
        # if isinstance(instance, AMPMinecraftInstance) and instance.running is True and instance.app_state == AMPInstanceState.ready:
        if isinstance(instance, MinecraftInstance) and instance.running is True:
            try:
                # Clear the console first, then the next update starts at our command.
                await instance.get_updates(format_data=True)
                await instance.send_console_message(msg=command)
                # We delay one second in an attempt to guarantee the console update we get is the whitelist message.
                # We may get the wrong message though.
                await asyncio.sleep(delay=1)
                await instance.get_updates(format_data=True)
            except (AMPAPIError, ConnectionError) as e:
                LOGGER.error(  # noqa: TRY400
                    "<%s.%s> | Failed to send the whitelist command. | Instance: %s | Action: %s | Error: %s",
                    __class__.__name__,
                    "whitelist_server",
                    instance.friendly_name,
                    action.value,
                    e,
                )
                return await context.send(
                    content=f"Failed to send the whitelist command to **{instance.friendly_name}**. {self.emoji_table.kuma_sad}",
                    ephemeral=True,
                    delete_after=self.message_timeout,
                )

            entries: list[str] = [entry.contents for entry in instance.console_entries if isinstance(entry, ConsoleEntries)]
            if len(entries) > 0:
                return await context.send(
                    content=entries[-1][:2000],
                    ephemeral=True,
                    delete_after=self.message_timeout,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            return await context.send(
                content=f"Failed to get console reply. {self.emoji_table.kuma_hmm}", ephemeral=True, delete_after=self.message_timeout
            )

        return await context.send(
            content=f"It appears the Instance is having trouble...{self.emoji_table.kuma_bleh}",
            ephemeral=True,
            delete_after=self.message_timeout,
        )

    @commands.hybrid_command(name="console_message", help="Send a message to the console.", aliases=["console", "cmsg"])
    @app_commands.autocomplete(server=autocomp_server_list)
    async def console_message(self, context: Context, server: str, message: str) -> discord.Message | None:
        await context.defer(ephemeral=True)

        instance: Optional[InstanceTypeAliases] = await self.fetch_instance(context=context, server=server)
        if instance is None:
            return None

        if instance.running is True:
            try:
                # By calling get_updates() early with how the API handles console entries guarantees the next entry in the console will
                # most likely be our console message and the response to it.
                await instance.get_updates(format_data=True)
                await instance.send_console_message(msg=message)
                await asyncio.sleep(delay=1)
                await instance.get_updates(format_data=True)
            except (AMPAPIError, ConnectionError) as e:
                LOGGER.error(  # noqa: TRY400
                    "<%s.%s> | Failed to send the console message. | Instance: %s | Error: %s",
                    __class__.__name__,
                    "console_message",
                    instance.friendly_name,
                    e,
                )
                return await context.send(
                    content=f"Failed to send the console message to **{instance.friendly_name}**. {self.emoji_table.kuma_sad}",
                    ephemeral=True,
                    delete_after=self.message_timeout,
                )
            console_content: str = "\n".join([entry.contents for entry in instance.console_entries if isinstance(entry, ConsoleEntries)])
            content: str = f"**Sent Message**: {message}\n**Response**:\n{console_content}"

            # Basic truncating of the content as 2k is the char limit.
            if len(content) > 2000:
                content = content[:1995] + "\n...."

            return await context.send(
                content=content,
                ephemeral=True,
                delete_after=self.message_timeout,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            # return await context.send(content=instance.console_entries[-1].contents, ephemeral=True, delete_after=self.message_timeout)
        await context.send(
            content=f"It appears the Instance is having trouble...{self.emoji_table.kuma_bleh}",
            ephemeral=True,
            delete_after=self.message_timeout,
        )
        return None

    @commands.hybrid_command(name="duplicate_role", help="Duplicate an AMP User Role", aliases=["role_dupe", "amprd", "amp_rd"])
    @commands.is_owner()
    @app_commands.autocomplete(source=autocomp_role_list)
    async def duplicate_amp_role(self, context: Context, source: str, new_role_name: str) -> discord.Message | None:
        await context.defer(ephemeral=True)

        # We look up the source role first. A bad ID never leaves an empty role on AMP.
        source_role: Optional[Role] = None
        try:
            res: Union[Role, Any] = await self.ADS.get_role(role_id=source, format_data=True)
            if isinstance(res, Role):
                source_role = res
        except AMPAPIError as e:
            LOGGER.error("Failed to locate Role ID: %s . | Error: %s", source, e)  # noqa: TRY400

        if source_role is None:
            return await context.send(
                content=f"Failed to locate Role ID: `{source}` {self.emoji_table.kuma_hmm}",
                ephemeral=True,
                delete_after=self.message_timeout,
            )

        new_role: Optional[Role] = None
        try:
            created: Union[ActionResult, Any] = await self.ADS.create_role(role_name=new_role_name, as_common_role=False, format_data=True)
            # A new role shows up in the autocomplete straight away.
            self._role_cache_time = 0.0
            if isinstance(created, ActionResult) and isinstance(created.result, str):
                res = await self.ADS.get_role(role_id=created.result, format_data=True)
                if isinstance(res, Role):
                    new_role = res
        except AMPAPIError as e:
            LOGGER.error("Failed to create the AMP Role: %s . | Error: %s", new_role_name, e)  # noqa: TRY400

        if new_role is None:
            return await context.send(
                content=f"Failed to create the AMP role **{new_role_name}**. {self.emoji_table.kuma_sad}",
                ephemeral=True,
                delete_after=self.message_timeout,
            )

        temp: list[str] = []
        for perm in source_role.permissions:
            try:
                # Only the leading `-` marks a denied permission. A node can hold an Instance ID, which has its own `-`.
                if perm.startswith("-"):
                    await self.ADS.set_amp_role_permission(role_id=new_role.id, permission_node=perm[1:], enabled=False)
                    temp.append(f"Set {perm[1:]}: **False**")
                else:
                    LOGGER.info(await self.ADS.set_amp_role_permission(role_id=new_role.id, permission_node=perm, enabled=True))
                    temp.append(f"Set {perm}: **True**")
            except AMPAPIError as e:
                LOGGER.error("Failed to set the AMP Role permission: %s . | Role: %s | Error: %s", perm, new_role.name, e)  # noqa: TRY400
                temp.append(f"Failed to set {perm}")

        content: str = f"Duplicated **{source_role.name}** to **{new_role.name}** with permissions: {self.emoji_table.kuma_star_eye}\n"
        content += "\n".join(temp)
        # Basic truncating, a big role is far past the 2k char limit.
        if len(content) > 2000:
            content = content[:1995] + "\n...."

        return await context.send(
            content=content,
            ephemeral=True,
            delete_after=self.message_timeout,
        )

    # TODO(@k8thekat): Convert to view with proper components?
    @commands.hybrid_command(
        name="instance_app_control",
        help="Perform certain actions on the Server.",
        aliases=["app_control", "apc", "iac", "iapp_control"],
    )
    @app_commands.autocomplete(server=autocomp_server_list)
    @app_commands.describe(action="The Instance application action to perform.")
    async def instance_app_control(
        self,
        context: Context,
        server: str,
        action: Literal["start", "stop", "restart", "update"],
    ) -> Optional[discord.Message]:
        await context.defer(ephemeral=True)

        instance: Optional[InstanceTypeAliases] = await self.fetch_instance(context=context, server=server)
        if instance is None:
            return None

        failed = False
        if instance.running is True:
            try:
                if action == "start":
                    if instance.app_state.name in ("ready", "starting", "installing", "stopping", "preparing_for_sleep"):
                        failed = True
                    else:
                        await instance.start_application()

                elif action == "stop":
                    if instance.app_state.name in ("stopped", "stopping"):
                        failed = True
                    else:
                        await instance.stop_application()

                elif action == "restart":
                    if instance.app_state.name in ("updating", "restarting", "installing"):
                        failed = True
                    else:
                        await instance.restart_application()

                elif action == "update":
                    if instance.app_state.name in ("updating", "restarting", "preparing_for_sleep", "awaiting_user_input"):
                        failed = True
                    else:
                        await instance.update_application()
            except AMPAPIError as e:
                LOGGER.error(  # noqa: TRY400
                    "<%s.%s> | Failed to %s the application. | Instance: %s | Error: %s",
                    __class__.__name__,
                    "instance_app_control",
                    action,
                    instance.friendly_name,
                    e,
                )
                return await context.send(
                    content=(
                        f"**{instance.friendly_name}** ran into an error. {self.emoji_table.kuma_crying}\n"
                        f"**Status**: `{instance.app_state.name}`"
                    ),
                    ephemeral=True,
                    delete_after=self.message_timeout,
                )

            if failed is True:
                return await context.send(
                    content=f"**{instance.friendly_name}** is already `{instance.app_state.name}`. {self.emoji_table.kuma_hmm}",
                    ephemeral=True,
                    delete_after=self.message_timeout,
                )

            await context.send(
                content=(
                    f"The {instance.module_display_name or instance.module} application on **{instance.friendly_name}** "
                    f"was {self.string_inflection(action)}. {self.emoji_table.kuma_wow}"
                ),
                ephemeral=True,
                delete_after=self.message_timeout,
            )
            return None

        # The Instance itself is not running, so there is no application to act on.
        return await context.send(
            content=f"**{instance.friendly_name}** isn't running, so there's no application to {action}. {self.emoji_table.kuma_shrug}",
            ephemeral=True,
            delete_after=self.message_timeout,
        )

    @commands.hybrid_command(name="instance_info", help="Retrieve relevant information about an AMP Instance", aliases=["aii", "ampii"])
    @app_commands.autocomplete(server=autocomp_server_list)
    async def instance_information(self, context: Context, server: str) -> Any:
        await context.defer(ephemeral=True)

        instance: Optional[InstanceTypeAliases] = await self.fetch_instance(context=context, server=server)
        if instance is None:
            return None

        if instance.running is False:
            return await context.send(
                content=f"**{instance.friendly_name}** isn't running, so there's nothing to report. {self.emoji_table.kuma_shrug}",
                ephemeral=True,
                delete_after=self.message_timeout,
            )

        # Application info - state, player count, uptime.
        try:
            status: Union[Status, StatusResponse] = await instance.get_application_status(format_data=True)
        except (AMPAPIError, ConnectionError) as e:
            LOGGER.error(  # noqa: TRY400
                "<%s.%s> | Failed to retrieve the application status. | Instance: %s | Error: %s",
                __class__.__name__,
                "instance_information",
                instance.friendly_name,
                e,
            )
            return await context.send(
                content=f"Failed to retrieve the application status for **{instance.friendly_name}**. {self.emoji_table.kuma_sad}",
                ephemeral=True,
                delete_after=self.message_timeout,
            )

        # Metrics - the analytics summary. Not all modules report it.
        analytics: Optional[Union[AnalyticsSummary, AnalyticsSummaryResponse]] = None
        try:
            analytics = await instance.get_analytics_summary(format_data=True)
        except AMPAPIError as e:
            LOGGER.warning(
                "<%s.%s> | Failed to retrieve the analytics summary. | Instance: %s | Error: %s",
                __class__.__name__,
                "instance_information",
                instance.friendly_name,
                e,
            )

        # Instance info - ID, friendly name, description, disk usage. `fetch_instance` refreshed it.
        embed = KumaEmbed(
            cog=self,
            title=f"__{instance.friendly_name}__",
            description=instance.description or "*No description set.*",
            color=discord.Color.green() if instance.running else discord.Color.red(),
        )
        embed.add_field(name="State:", value=f"`{instance.app_state.name}`", inline=True)
        if isinstance(status, Status):
            embed.add_field(name="Uptime:", value=f"`{status.uptime}`", inline=True)
        # A Generic Instance has no display name.
        embed.add_field(name="Module:", value=f"`{instance.module_display_name or instance.module}`", inline=True)

        if isinstance(status, Status) and isinstance(status.metrics, Metrics):
            for label, metric in (
                ("Players", status.metrics.active_users),
                ("CPU", status.metrics.cpu_usage),
                ("Memory", status.metrics.memory_usage),
            ):
                embed.add_field(name=f"{label}:", value=f"`{metric.raw_value}/{metric.max_value}{metric.units}`", inline=True)

        embed.add_field(name="Disk Usage:", value=f"`{instance.disk_usage_mb}MB`", inline=True)
        embed.add_field(name="Instance ID:", value=f"`{instance.instance_id}`", inline=False)

        if isinstance(analytics, AnalyticsSummary):
            top_players: list[AnalyticsTopPlayers] = [player for player in analytics.top_players if isinstance(player, AnalyticsTopPlayers)]
            if len(top_players) > 0:
                top: str = "\n".join(f"- **{player.username}** - {player.display_session_time}" for player in top_players[:5])
                embed.add_field(name="Top Players:", value=top, inline=False)

        return await context.send(embed=embed, files=embed.attachments, ephemeral=True, delete_after=self.message_timeout)

    gatekeeper_group = app_commands.Group(name="gatekeeper", description="Manage the Gatekeeper AMP commands.")
    access_group = app_commands.Group(
        name="access",
        description="Manage who can use the Gatekeeper commands on each AMP Instance.",
        parent=gatekeeper_group,
    )

    @access_group.command(name="add", description="Give a user full access to an AMP Instance.")
    @app_commands.check(_is_owner)
    @app_commands.describe(user="The user to give access to.", server="The AMP Instance to give access to.")
    @app_commands.autocomplete(server=autocomp_server_list)
    async def access_add(self, interaction: discord.Interaction, user: discord.User, server: str) -> None:
        """Give a user full access to an AMP Instance."""
        # We check the ID against the Instance list, which needs AMP.
        if self.connected is False:
            await interaction.response.send_message(
                content=f"AMP isn't reachable right now, try again in a minute. {self.emoji_table.kuma_sad}",
                ephemeral=True,
            )
            return

        instance: Optional[InstanceTypeAliases] = None
        for entry in self.servers:
            if entry.instance_id == server:
                instance = entry
                break

        if instance is None:
            await interaction.response.send_message(
                content=f"Failed to get instance by ID: `{server}` {self.emoji_table.kuma_sad}",
                ephemeral=True,
            )
            return

        if server in self.access.get(user.id, set()):
            await interaction.response.send_message(
                content=f"**{user.display_name}** already has access to **{instance.friendly_name}**. {self.emoji_table.kuma_shrug}",
                ephemeral=True,
            )
            return

        async with self.bot.pool.acquire() as conn:
            await conn.execute("""INSERT OR IGNORE INTO gatekeeper_access(user_id, instance_id) VALUES(?, ?)""", user.id, server)
        self.access.setdefault(user.id, set()).add(server)
        LOGGER.info(
            "<%s.%s> | Granted | User: %s | Instance: %s | By: %s",
            __class__.__name__,
            "access_add",
            user.id,
            instance.friendly_name,
            interaction.user.id,
        )
        await interaction.response.send_message(
            content=f"Gave **{user.display_name}** access to **{instance.friendly_name}**. {self.emoji_table.kuma_happy}",
            ephemeral=True,
        )

    @access_group.command(name="remove", description="Take a user's access to an AMP Instance away.")
    @app_commands.check(_is_owner)
    @app_commands.describe(user="The user to take access from.", server="The AMP Instance to take the user's access from.")
    @app_commands.autocomplete(server=autocomp_server_list)
    async def access_remove(self, interaction: discord.Interaction, user: discord.User, server: str) -> None:
        """Take a user's access to an AMP Instance away."""
        # An Instance deleted from AMP keeps its rows, so the name falls back to the ID.
        name: str = server
        for entry in self.servers:
            if entry.instance_id == server:
                name = entry.friendly_name
                break

        granted: Optional[set[str]] = self.access.get(user.id)
        if granted is None or server not in granted:
            await interaction.response.send_message(
                content=f"**{user.display_name}** doesn't have access to **{name}**. {self.emoji_table.kuma_shrug}",
                ephemeral=True,
            )
            return

        async with self.bot.pool.acquire() as conn:
            await conn.execute("""DELETE FROM gatekeeper_access WHERE user_id = ? AND instance_id = ?""", user.id, server)
        granted.discard(server)
        # A user with no Instances left drops out of the cache, so the autocomplete shows them "No Access".
        if len(granted) == 0:
            del self.access[user.id]
        LOGGER.info(
            "<%s.%s> | Revoked | User: %s | Instance: %s | By: %s",
            __class__.__name__,
            "access_remove",
            user.id,
            name,
            interaction.user.id,
        )
        await interaction.response.send_message(
            content=f"Took **{user.display_name}**'s access to **{name}** away. {self.emoji_table.kuma_happy}",
            ephemeral=True,
        )

    @access_group.command(name="list", description="Show who has access to each AMP Instance.")
    @app_commands.check(_is_owner)
    @app_commands.describe(user="Only show this user's access.")
    async def access_list(self, interaction: discord.Interaction, user: Optional[discord.User] = None) -> None:
        """Show who has access to each AMP Instance."""
        names: dict[str, str] = {entry.instance_id: entry.friendly_name for entry in self.servers}
        user_ids: list[int] = sorted(self.access) if user is None else [user.id]

        lines: list[str] = []
        for user_id in user_ids:
            # An Instance missing from AMP shows its ID.
            instances: list[str] = sorted(names.get(instance_id, instance_id) for instance_id in self.access.get(user_id, set()))
            if len(instances) > 0:
                lines.append(f"- <@{user_id}> {self.unicode.middle_dot} {', '.join(instances)}")

        if len(lines) == 0:
            nobody: str = "Nobody has access" if user is None else f"**{user.display_name}** has no access"
            await interaction.response.send_message(
                content=f"{nobody} to an AMP Instance. {self.emoji_table.kuma_shrug}",
                ephemeral=True,
            )
            return

        content: str = f"**Gatekeeper Access** ({len(lines)})\n" + "\n".join(lines)
        # Basic truncating of the content as 2k is the char limit.
        if len(content) > 2000:
            content = content[:1995] + "\n...."
        await interaction.response.send_message(
            content=content,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(bot: Kuma_Kuma) -> None:  # noqa: D103 # docstring
    await bot.add_cog(Gatekeeper(bot=bot))

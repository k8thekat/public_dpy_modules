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

Modelled after RoboDanny's reminder cog by Rapptz (MPL-2.0).
Source: https://github.com/Rapptz/RoboDanny/blob/rewrite/cogs/reminder.py
The commands, the snooze button and the way the next reminder is waited on follow it. The time parsing is ported as
`utils/time.py`, which carries RoboDanny's license notice.

"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import logging
import random
import sqlite3
import textwrap
from typing import TYPE_CHECKING, Optional, Self

import aiohttp
import dateutil.tz
import discord
from discord.ext import commands

from utils import KumaCog as Cog, KumaContext as Context
from utils.embeds import KumaEmbed
from utils.formats import plural
from utils.time import FutureTime, UserFriendlyTime, find_timezone, format_relative, human_timedelta, parse_bcp47_timezones

if TYPE_CHECKING:
    from sqlite3 import Row

    from kuma_kuma import Kuma_Kuma
    from utils.time import FriendlyTimeResult, TimeZone


LOGGER = logging.getLogger(__name__)

REMINDER_SETUP_SQL = """
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY NOT NULL,
    userid INTEGER NOT NULL,
    channelid INTEGER NOT NULL,
    content TEXT NOT NULL,
    created REAL NOT NULL,
    expires REAL NOT NULL,
    jump_url TEXT)
"""

# Kept apart from `user_settings`, the preferences panel shows every column there as an on/off toggle.
USER_TIMEZONE_SETUP_SQL = """
CREATE TABLE IF NOT EXISTS user_timezones (
    userid INTEGER PRIMARY KEY NOT NULL,
    timezone TEXT NOT NULL)
"""

# asyncio.sleep can only wait about 48 days reliably, we cap it at 40.
# See: http://bugs.python.org/issue20493
MAX_SLEEP_DAYS: int = 40

# Anything due this soon skips the database and waits in memory.
SHORT_REMINDER_SECONDS: int = 60

MAX_REMINDER_LENGTH: int = 1500


class ReminderEntry:
    """One reminder, either a row from the `reminders` table or a short one held in memory."""

    __slots__ = ("channel_id", "content", "created", "expires", "id", "jump_url", "user_id")

    def __init__(
        self,
        *,
        reminder_id: Optional[int],
        user_id: int,
        channel_id: int,
        content: str,
        created: datetime.datetime,
        expires: datetime.datetime,
        jump_url: Optional[str] = None,
    ) -> None:
        self.id: Optional[int] = reminder_id
        self.user_id: int = user_id
        self.channel_id: int = channel_id
        self.content: str = content
        self.created: datetime.datetime = created
        self.expires: datetime.datetime = expires
        self.jump_url: Optional[str] = jump_url

    def __repr__(self) -> str:
        return f"<ReminderEntry id={self.id} user_id={self.user_id} expires={self.expires}>"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, ReminderEntry) and self.id == other.id

    def __hash__(self) -> int:
        return hash(self.id)

    @classmethod
    def from_row(cls, row: Row) -> Self:
        return cls(
            reminder_id=row["id"],
            user_id=row["userid"],
            channel_id=row["channelid"],
            content=row["content"],
            created=datetime.datetime.fromtimestamp(row["created"], tz=datetime.UTC),
            expires=datetime.datetime.fromtimestamp(row["expires"], tz=datetime.UTC),
            jump_url=row["jump_url"],
        )


class SnoozeModal(discord.ui.Modal, title="Snooze"):
    duration: discord.ui.Label[SnoozeModal] = discord.ui.Label(
        text="Duration",
        description="How long until I remind you again.",
        component=discord.ui.TextInput(placeholder="10 minutes", default="10 minutes", min_length=2),
    )

    def __init__(self, parent: ReminderView, cog: Reminder, reminder: ReminderEntry) -> None:
        super().__init__()
        self.parent: ReminderView = parent
        self.cog: Reminder = cog
        self.reminder: ReminderEntry = reminder

    async def on_submit(self, interaction: discord.Interaction) -> None:
        duration_input = self.duration.component
        if not isinstance(duration_input, discord.ui.TextInput):
            return

        tzinfo: datetime.tzinfo = await self.cog.get_tzinfo(interaction.user.id)
        try:
            when: datetime.datetime = FutureTime(
                duration_input.value,
                now=interaction.created_at.astimezone(tzinfo),
                tzinfo=tzinfo,
            ).dt
        except commands.BadArgument:
            await interaction.response.send_message(
                content=(
                    f'I could not understand that duration, try something like "5 minutes" or "1 hour". {self.cog.emoji_table.kuma_hmm}'
                ),
                ephemeral=True,
            )
            return

        self.parent.snooze.disabled = True
        await interaction.response.edit_message(view=self.parent)

        snoozed: ReminderEntry = await self.cog.create_reminder(
            when,
            user_id=self.reminder.user_id,
            channel_id=self.reminder.channel_id,
            content=self.reminder.content,
            created=interaction.created_at,
            jump_url=self.reminder.jump_url,
        )
        delta: str = human_timedelta(when, source=snoozed.created)
        await interaction.followup.send(
            content=f"Alright {interaction.user.mention}, I've snoozed your reminder for {delta}: {self.reminder.content}",
            ephemeral=True,
        )


class ReminderView(discord.ui.View):
    message: Optional[discord.Message] = None

    def __init__(self, *, cog: Reminder, reminder: ReminderEntry) -> None:
        super().__init__(timeout=300)
        self.cog: Reminder = cog
        self.reminder: ReminderEntry = reminder
        if reminder.jump_url is not None:
            self.add_item(discord.ui.Button(url=reminder.jump_url, label="Go to original message"))
        self.snooze: discord.ui.Button[ReminderView] = discord.ui.Button(label="Snooze", style=discord.ButtonStyle.blurple)
        self.snooze.callback = self.snooze_callback
        self.add_item(self.snooze)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.reminder.user_id:
            await interaction.response.send_message(
                content=f"This snooze button is not for you, sorry! {self.cog.emoji_table.kuma_pout}",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self) -> None:
        self.snooze.disabled = True
        if self.message is None:
            return
        try:
            await self.message.edit(view=self)
        except discord.HTTPException:
            pass

    async def snooze_callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(SnoozeModal(parent=self, cog=self.cog, reminder=self.reminder))


class ConfirmView(discord.ui.View):
    """A yes or no prompt for `reminder clear`, only the person who ran the command can answer it."""

    def __init__(self, *, author_id: int, timeout: float = 60) -> None:
        super().__init__(timeout=timeout)
        self.author_id: int = author_id
        self.value: Optional[bool] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(content="This prompt is not for you.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.red)
    async def confirm_callback(self, interaction: discord.Interaction, button: discord.ui.Button[Self]) -> None:  # noqa: ARG002
        self.value = True
        await interaction.response.edit_message(view=None)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.grey)
    async def cancel_callback(self, interaction: discord.Interaction, button: discord.ui.Button[Self]) -> None:  # noqa: ARG002
        self.value = False
        await interaction.response.edit_message(view=None)
        self.stop()


class Reminder(Cog):
    """Reminders to do something."""

    def __init__(self, bot: Kuma_Kuma) -> None:
        super().__init__(bot=bot)
        self._have_data: asyncio.Event = asyncio.Event()
        self._current_reminder: Optional[ReminderEntry] = None
        self._task: Optional[asyncio.Task[None]] = None
        # Short reminders never touch the database. We keep their tasks here to stop them being garbage collected.
        self._short_tasks: set[asyncio.Task[None]] = set()
        self._timezone_cache: dict[int, Optional[str]] = {}

    async def cog_load(self) -> None:
        async with self.bot.pool.acquire() as conn:
            await conn.execute(REMINDER_SETUP_SQL)
            await conn.execute(USER_TIMEZONE_SETUP_SQL)

        # Fills in the "Pacific Time" style names from CLDR. If it fails we fall back to the manual aliases.
        try:
            await parse_bcp47_timezones()
        except (aiohttp.ClientError, TimeoutError):
            LOGGER.warning("<%s.%s> | Unable to fetch the CLDR timezone names, using the defaults.", __class__.__name__, "cog_load")

        self._task = asyncio.create_task(self.dispatch_reminders())

    async def cog_unload(self) -> None:
        if self._task is not None:
            self._task.cancel()
        for task in self._short_tasks:
            task.cancel()

    def restart_dispatch(self) -> None:
        """Start the reminder loop over, used when the reminder it is waiting on changes."""
        if self._task is not None:
            self._task.cancel()
        self._task = asyncio.create_task(self.dispatch_reminders())

    async def get_timezone(self, user_id: int) -> Optional[str]:
        """The IANA timezone a user set, eg. `America/Los_Angeles`.

        Parameters
        ----------
        user_id : :class:`int`
            The Discord user ID.

        Returns
        -------
        :class:`Optional[str]`
            The timezone name, or None when they never set one.

        """
        if user_id in self._timezone_cache:
            return self._timezone_cache[user_id]

        async with self.bot.pool.acquire() as conn:
            row: Optional[Row] = await conn.fetchone("""SELECT timezone FROM user_timezones WHERE userid = ?""", user_id)
        timezone: Optional[str] = None if row is None else row["timezone"]
        self._timezone_cache[user_id] = timezone
        return timezone

    async def get_tzinfo(self, user_id: int) -> datetime.tzinfo:
        """The user's timezone as a :class:`datetime.tzinfo`, UTC when they never set one."""
        timezone: Optional[str] = await self.get_timezone(user_id)
        if timezone is None:
            return datetime.UTC
        return dateutil.tz.gettz(timezone) or datetime.UTC

    async def get_active_reminder(self, *, days: int = MAX_SLEEP_DAYS) -> Optional[ReminderEntry]:
        """The next reminder due within `days`, overdue ones included."""
        cutoff: float = (discord.utils.utcnow() + datetime.timedelta(days=days)).timestamp()
        async with self.bot.pool.acquire() as conn:
            row: Optional[Row] = await conn.fetchone("""SELECT * FROM reminders WHERE expires < ? ORDER BY expires LIMIT 1""", cutoff)
        return None if row is None else ReminderEntry.from_row(row)

    async def wait_for_active_reminder(self, *, days: int = MAX_SLEEP_DAYS) -> Optional[ReminderEntry]:
        """Returns the next reminder, or waits until `create_reminder` tells us a new reminder was saved."""
        reminder: Optional[ReminderEntry] = await self.get_active_reminder(days=days)
        if reminder is not None:
            self._have_data.set()
            return reminder

        self._have_data.clear()
        self._current_reminder = None
        # Check back daily, a reminder past `MAX_SLEEP_DAYS` only comes into range as time passes.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._have_data.wait(), timeout=86400)
        # Can be None if it was deleted before we got here, the loop just comes back around.
        return await self.get_active_reminder(days=days)

    async def dispatch_reminders(self) -> None:
        """Sleeps until the next reminder is due and sends it, forever."""
        try:
            while not self.bot.is_closed():
                reminder: Optional[ReminderEntry] = await self.wait_for_active_reminder()
                self._current_reminder = reminder
                if reminder is None:
                    continue

                now: datetime.datetime = discord.utils.utcnow()
                if reminder.expires >= now:
                    await asyncio.sleep((reminder.expires - now).total_seconds())

                async with self.bot.pool.acquire() as conn:
                    await conn.execute("""DELETE FROM reminders WHERE id = ?""", reminder.id)
                await self.send_reminder(reminder)

        except asyncio.CancelledError:
            raise
        except (OSError, discord.ConnectionClosed, sqlite3.Error):
            LOGGER.exception("<%s.%s> | The reminder loop stopped, restarting it.", __class__.__name__, "dispatch_reminders")
            # A short pause so a database that keeps failing doesn't spin us in a tight loop.
            await asyncio.sleep(5)
            self._task = asyncio.create_task(self.dispatch_reminders())

    async def short_reminder(self, seconds: float, reminder: ReminderEntry) -> None:
        await asyncio.sleep(seconds)
        await self.send_reminder(reminder)

    async def create_reminder(
        self,
        when: datetime.datetime,
        *,
        user_id: int,
        channel_id: int,
        content: str,
        created: datetime.datetime,
        jump_url: Optional[str] = None,
    ) -> ReminderEntry:
        """Save a reminder and wake the reminder loop if it is due before the one it's waiting on.

        Parameters
        ----------
        when : :class:`datetime.datetime`
            When to send the reminder.
        user_id : :class:`int`
            Who to remind.
        channel_id : :class:`int`
            Where to send it.
        content : :class:`str`
            What to remind them of.
        created : :class:`datetime.datetime`
            When the reminder was asked for, used for the "2 hours ago" in the reminder.
        jump_url : :class:`Optional[str]`, optional
            The message the "Go to original message" button links to, by default None.

        Returns
        -------
        :class:`ReminderEntry`
            The reminder, its `id` is None when it was short enough to wait in memory.

        """
        reminder: ReminderEntry = ReminderEntry(
            reminder_id=None,
            user_id=user_id,
            channel_id=channel_id,
            content=content,
            created=created,
            expires=when,
            jump_url=jump_url,
        )
        delta: float = (when - created).total_seconds()
        if delta <= SHORT_REMINDER_SECONDS:
            task: asyncio.Task[None] = asyncio.create_task(self.short_reminder(delta, reminder))
            self._short_tasks.add(task)
            task.add_done_callback(self._short_tasks.discard)
            return reminder

        async with self.bot.pool.acquire() as conn:
            row: Optional[Row] = await conn.fetchone(
                """INSERT INTO reminders (userid, channelid, content, created, expires, jump_url) VALUES (?, ?, ?, ?, ?, ?) RETURNING id""",
                user_id,
                channel_id,
                content,
                created.timestamp(),
                when.timestamp(),
                jump_url,
            )
        if row is not None:
            reminder.id = row["id"]

        # Only wake the loop for reminders it can actually sleep on.
        if delta <= MAX_SLEEP_DAYS * 86400:
            self._have_data.set()

        # Is this one due before the reminder the loop is already waiting on?
        if self._current_reminder is not None and when < self._current_reminder.expires:
            self.restart_dispatch()

        return reminder

    async def send_reminder(self, reminder: ReminderEntry) -> None:
        """Ping the reminder's owner in the channel they set it in, or DM them if we can't get to it anymore."""
        content: str = f"<@{reminder.user_id}>, {format_relative(reminder.created)}: {reminder.content}"
        # Only the person who set the reminder gets pinged, whatever they wrote in it.
        mentions: discord.AllowedMentions = discord.AllowedMentions(
            everyone=False,
            roles=False,
            users=[discord.Object(id=reminder.user_id)],
        )
        view: ReminderView = ReminderView(cog=self, reminder=reminder)

        try:
            channel = self.bot.get_channel(reminder.channel_id) or await self.bot.fetch_channel(reminder.channel_id)
            if isinstance(channel, discord.abc.Messageable):
                view.message = await channel.send(content=content, view=view, allowed_mentions=mentions)
                return
        except discord.HTTPException:
            pass

        LOGGER.warning(
            "<%s.%s> | Unable to send a reminder to its channel, trying their DMs. | Reminder: %s",
            __class__.__name__,
            "send_reminder",
            reminder,
        )
        try:
            user: discord.User = self.bot.get_user(reminder.user_id) or await self.bot.fetch_user(reminder.user_id)
            view.message = await user.send(content=content, view=view, allowed_mentions=mentions)
        except discord.HTTPException:
            LOGGER.warning("<%s.%s> | Unable to DM a reminder either. | Reminder: %s", __class__.__name__, "send_reminder", reminder)

    @commands.group(name="reminder", aliases=["timer", "remind", "remindme"], invoke_without_command=True, usage="<when>")
    async def reminder(self, context: Context, *, when: str) -> None:
        """Reminds you of something after a certain amount of time.

        The input can be any direct date (e.g. YYYY-MM-DD) or a human
        readable offset. Examples:

        - "next thursday at 3pm do something funny"
        - "do the dishes tomorrow"
        - "in 3 days do the thing"
        - "2d unmute someone"

        Times are in UTC unless a timezone is specified
        using the "timezone set" command.
        """
        # We parse it here so a typo gets a friendly reply, the bot's error handler treats a `BadArgument` as a bug.
        try:
            result: FriendlyTimeResult = await UserFriendlyTime(commands.clean_content, default="...").convert(context, when)
        except commands.BadArgument as e:
            await context.send(content=f"{e} {self.emoji_table.kuma_hmm}", delete_after=self.message_timeout)
            return

        if len(result.arg) >= MAX_REMINDER_LENGTH:
            await context.send(
                content=f"Reminder must be fewer than {MAX_REMINDER_LENGTH} characters. {self.emoji_table.kuma_pout}",
                delete_after=self.message_timeout,
            )
            return

        delta: str = human_timedelta(result.dt, source=context.message.created_at)
        message: str = f"Alright {context.author.mention}, in {delta}: {result.arg}"
        timezone: Optional[str] = await self.get_timezone(context.author.id)
        # 10% chance of advertising timezone support.
        if timezone is None and random.randint(0, 10) == 5:  # noqa: S311
            message += f'\n\n\N{ELECTRIC LIGHT BULB} Did you know you can set your timezone with "{context.clean_prefix}timezone set"?'

        # This message is what the "Go to original message" button links to, since the bot deletes the command message.
        # So it stays up, no `delete_after`.
        sent: discord.Message = await context.send(content=message, allowed_mentions=discord.AllowedMentions.none())
        await self.create_reminder(
            result.dt,
            user_id=context.author.id,
            channel_id=context.channel.id,
            content=result.arg,
            created=context.message.created_at,
            jump_url=sent.jump_url,
        )

    @reminder.command(name="list", ignore_extra=False)
    async def reminder_list(self, context: Context) -> None:
        """Shows the 10 latest currently running reminders."""
        async with self.bot.pool.acquire() as conn:
            rows: list[Row] = await conn.fetchall(
                """SELECT * FROM reminders WHERE userid = ? ORDER BY expires LIMIT 10""",
                context.author.id,
            )

        if len(rows) == 0:
            await context.send(content=f"No currently running reminders. {self.emoji_table.kuma_shrug}", delete_after=self.message_timeout)
            return

        embed: KumaEmbed = KumaEmbed(cog=self, title="Reminders")
        if len(rows) == 10:
            embed.description = "Only showing up to 10 reminders."
        else:
            embed.description = f"{plural(len(rows)):reminder}"

        for row in rows:
            reminder: ReminderEntry = ReminderEntry.from_row(row)
            embed.add_field(
                name=f"{reminder.id}: {format_relative(reminder.expires)}",
                value=textwrap.shorten(reminder.content, width=512),
                inline=False,
            )

        await context.send(embed=embed, files=embed.attachments, delete_after=self.message_timeout)

    @reminder.command(name="delete", aliases=["remove", "cancel"], ignore_extra=False)
    async def reminder_delete(self, context: Context, *, reminder_id: int) -> None:
        """Deletes a reminder by its ID.

        To get a reminder ID, use the reminder list command.

        You must own the reminder to delete it, obviously.
        """
        async with self.bot.pool.acquire() as conn:
            row: Optional[Row] = await conn.fetchone(
                """DELETE FROM reminders WHERE id = ? AND userid = ? RETURNING id""",
                reminder_id,
                context.author.id,
            )

        if row is None:
            await context.send(
                content=f"Could not delete any reminders with that ID. {self.emoji_table.kuma_sad}",
                delete_after=self.message_timeout,
            )
            return

        # If the loop is waiting on the one we just deleted.
        if self._current_reminder is not None and self._current_reminder.id == reminder_id:
            self.restart_dispatch()

        await context.send(content=f"Successfully deleted reminder. {self.emoji_table.kuma_happy}", delete_after=self.message_timeout)

    @reminder.command(name="clear", ignore_extra=False)
    async def reminder_clear(self, context: Context) -> None:
        """Clears all reminders you have set."""
        async with self.bot.pool.acquire() as conn:
            row: Optional[Row] = await conn.fetchone("""SELECT COUNT(*) AS total FROM reminders WHERE userid = ?""", context.author.id)
        total: int = 0 if row is None else row["total"]
        if total == 0:
            await context.send(
                content=f"You do not have any reminders to delete. {self.emoji_table.kuma_shrug}",
                delete_after=self.message_timeout,
            )
            return

        view: ConfirmView = ConfirmView(author_id=context.author.id)
        prompt: discord.Message = await context.send(
            content=f"Are you sure you want to delete {plural(total):reminder}?",
            view=view,
            delete_after=self.message_timeout,
        )
        await view.wait()
        if view.value is not True:
            await prompt.edit(content=f"Aborting. {self.emoji_table.kuma_shrug}", view=None)
            return

        async with self.bot.pool.acquire() as conn:
            await conn.execute("""DELETE FROM reminders WHERE userid = ?""", context.author.id)

        if self._current_reminder is not None and self._current_reminder.user_id == context.author.id:
            self.restart_dispatch()

        await prompt.edit(content=f"Successfully deleted {plural(total):reminder}. {self.emoji_table.kuma_happy}", view=None)

    @commands.group(name="timezone", invoke_without_command=True)
    async def timezone(self, context: Context) -> None:
        """Commands related to managing or retrieving timezone info."""
        await context.send_help(context.command)

    @timezone.command(name="set")
    async def timezone_set(self, context: Context, *, timezone: str) -> None:
        """Sets your timezone.

        This is used to convert times to your local timezone when
        using the reminder command.
        """
        found: Optional[TimeZone] = find_timezone(timezone)
        if found is None:
            await context.send(
                content=f"Could not find timezone for {timezone!r}. {self.emoji_table.kuma_sad}",
                delete_after=self.message_timeout,
            )
            return

        async with self.bot.pool.acquire() as conn:
            await conn.execute(
                """INSERT INTO user_timezones (userid, timezone) VALUES (?, ?)
                ON CONFLICT (userid) DO UPDATE SET timezone = excluded.timezone""",
                context.author.id,
                found.key,
            )
        self._timezone_cache.pop(context.author.id, None)
        await context.send(
            content=f"Your timezone has been set to {found.label} (IANA ID: {found.key}). {self.emoji_table.kuma_happy}",
            delete_after=self.message_timeout,
        )

    @timezone.command(name="info")
    async def timezone_info(self, context: Context, *, timezone: str) -> None:
        """Retrieves info about a timezone."""
        found: Optional[TimeZone] = find_timezone(timezone)
        if found is None:
            await context.send(
                content=f"Could not find timezone for {timezone!r}. {self.emoji_table.kuma_sad}",
                delete_after=self.message_timeout,
            )
            return

        embed: KumaEmbed = KumaEmbed(cog=self, title=found.key)
        now: datetime.datetime = discord.utils.utcnow().astimezone(dateutil.tz.gettz(found.key))
        embed.add_field(name="Current Time", value=now.strftime("%Y-%m-%d %I:%M %p"))

        offset: Optional[datetime.timedelta] = now.utcoffset()
        if offset is not None:
            minutes, _ = divmod(int(offset.total_seconds()), 60)
            hours, minutes = divmod(minutes, 60)
            embed.add_field(name="UTC Offset", value=f"{hours:+03d}:{minutes:02d}")

        await context.send(embed=embed, files=embed.attachments, delete_after=self.message_timeout)

    @timezone.command(name="get")
    async def timezone_get(self, context: Context, *, user: discord.User = commands.Author) -> None:
        """Shows the timezone of a user."""
        timezone: Optional[str] = await self.get_timezone(user.id)
        if timezone is None:
            await context.send(
                content=f"{user} has not set their timezone. {self.emoji_table.kuma_shrug}",
                delete_after=self.message_timeout,
            )
            return

        now: str = discord.utils.utcnow().astimezone(dateutil.tz.gettz(timezone)).strftime("%Y-%m-%d %I:%M %p")
        if user.id != context.author.id:
            await context.send(content=f"The current time for {user} is {now}.", delete_after=self.message_timeout)
            return

        # Show their own timezone for a moment, then hide it again.
        message: discord.Message = await context.send(
            content=f"Your timezone is {timezone!r}. The current time is {now}.",
            delete_after=self.message_timeout,
        )
        await asyncio.sleep(5)
        await message.edit(content=f"Your current time is {now}.")

    @timezone.command(name="clear")
    async def timezone_clear(self, context: Context) -> None:
        """Clears your timezone."""
        async with self.bot.pool.acquire() as conn:
            await conn.execute("""DELETE FROM user_timezones WHERE userid = ?""", context.author.id)
        self._timezone_cache.pop(context.author.id, None)
        await context.send(content=f"Your timezone has been cleared. {self.emoji_table.kuma_happy}", delete_after=self.message_timeout)


async def setup(bot: Kuma_Kuma) -> None:  # noqa: D103
    await bot.add_cog(Reminder(bot=bot))

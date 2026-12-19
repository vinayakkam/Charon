"""Reusable button views: page through embeds, confirm a destructive action."""

from __future__ import annotations

import contextlib

import discord

from charon.bot import embeds


class Paginator(discord.ui.View):
    """◀ ▶ buttons with a page counter. Only the person who ran the command can page."""

    def __init__(self, pages: list[discord.Embed], owner_id: int, *, timeout: float = 300) -> None:
        if not pages:
            raise ValueError("Paginator needs at least one page")
        super().__init__(timeout=timeout)
        self.pages = pages
        self.owner_id = owner_id
        self.index = 0
        self.message: discord.Message | discord.InteractionMessage | None = None
        self._sync_buttons()

    @property
    def needed(self) -> bool:
        return len(self.pages) > 1

    def _sync_buttons(self) -> None:
        self.previous.disabled = self.index == 0
        self.next.disabled = self.index >= len(self.pages) - 1
        self.counter.label = f"{self.index + 1} / {len(self.pages)}"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message(
            embed=embeds.error(
                "These buttons belong to the person who ran the command.",
                "Run the command yourself to get your own pages.",
                now=discord.utils.utcnow(),
            ),
            ephemeral=True,
        )
        return False

    async def _show(self, interaction: discord.Interaction) -> None:
        self._sync_buttons()
        await interaction.response.edit_message(embed=self.pages[self.index], view=self)

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def previous(
        self, interaction: discord.Interaction, _: discord.ui.Button[Paginator]
    ) -> None:
        self.index = max(0, self.index - 1)
        await self._show(interaction)

    @discord.ui.button(label="1 / 1", style=discord.ButtonStyle.secondary, disabled=True)
    async def counter(
        self, interaction: discord.Interaction, _: discord.ui.Button[Paginator]
    ) -> None:
        await interaction.response.defer()  # label only; never clickable

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def next(self, interaction: discord.Interaction, _: discord.ui.Button[Paginator]) -> None:
        self.index = min(len(self.pages) - 1, self.index + 1)
        await self._show(interaction)

    async def on_timeout(self) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        if self.message is not None:
            # Message deleted or interaction expired: nothing left to update.
            with contextlib.suppress(discord.HTTPException):
                await self.message.edit(view=self)


class ConfirmView(discord.ui.View):
    """Confirm / Cancel. `result` is True, False, or None on timeout."""

    def __init__(self, owner_id: int, *, confirm_label: str, timeout: float = 60) -> None:
        super().__init__(timeout=timeout)
        self.owner_id = owner_id
        self.result: bool | None = None
        self.confirm.label = confirm_label

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.owner_id

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(
        self, interaction: discord.Interaction, _: discord.ui.Button[ConfirmView]
    ) -> None:
        self.result = True
        await interaction.response.defer()
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(
        self, interaction: discord.Interaction, _: discord.ui.Button[ConfirmView]
    ) -> None:
        self.result = False
        await interaction.response.defer()
        self.stop()


class LinkButtons(discord.ui.View):
    """A row of plain link buttons ("Open on GitHub", "README"). No callbacks, no timeout."""

    def __init__(self, links: list[tuple[str, str]]) -> None:
        super().__init__(timeout=None)
        for label, url in links[:5]:
            self.add_item(discord.ui.Button(label=label, url=url, style=discord.ButtonStyle.link))

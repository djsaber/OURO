"""Approval, question and review interaction panels."""

from typing import Literal

from textual.message import Message

from ouro.tui.runtime.models import PendingInteraction


class ReplyChanged(Message):
    """Request a change of composer ownership for the current wait."""

    def __init__(
        self, interaction: PendingInteraction | None, reply: Literal["feedback", "freeform"] | None
    ):
        super().__init__()
        self.interaction = interaction
        self.reply = reply

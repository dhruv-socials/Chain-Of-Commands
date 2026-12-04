"""Typed message bus. Any agent can message any other, within limits.

Defences from the research draft:
- every message carries a sender tag and a type;
- message bodies reach other agents only inside a marked <data> block (never as instructions);
- per-agent caps and repeat detection stop the step-repetition loops MAST found most common.
"""

from __future__ import annotations

import hashlib
import html
from collections import Counter

from .models import Message, MessageType


class MessageBus:
    def __init__(self, max_per_agent: int = 20, max_repeats: int = 2, messages: list[Message] | None = None):
        self.max_per_agent = max_per_agent
        self.max_repeats = max_repeats
        self.messages: list[Message] = list(messages or [])
        self._sent = Counter(m.sender for m in self.messages)
        self._fingerprints = Counter(self._fp(m) for m in self.messages)
        self.dropped: list[tuple[Message, str]] = []

    @staticmethod
    def _fp(m: Message) -> str:
        return hashlib.sha1(f"{m.sender}|{m.recipient}|{m.type}|{m.body.strip().lower()}".encode()).hexdigest()

    def send(self, type: MessageType, sender: str, recipient: str, body: str, round: int = 0) -> Message | None:
        msg = Message(id=len(self.messages) + 1, type=type, sender=sender, recipient=recipient, body=body[:4000], round=round)
        if self._sent[sender] >= self.max_per_agent:
            self.dropped.append((msg, "sender over message cap"))
            return None
        fp = self._fp(msg)
        if self._fingerprints[fp] >= self.max_repeats:
            self.dropped.append((msg, "repeated message (loop guard)"))
            return None
        self._sent[sender] += 1
        self._fingerprints[fp] += 1
        self.messages.append(msg)
        return msg

    def inbox(self, agent: str, since_round: int = 0) -> list[Message]:
        return [m for m in self.messages if m.recipient in (agent, "*") and m.sender != agent and m.round >= since_round]

    def render_inbox(self, agent: str, since_round: int = 0) -> str:
        """Messages for an agent, wrapped as untrusted data with sender tags."""
        msgs = self.inbox(agent, since_round)
        if not msgs:
            return "(no messages)"
        parts = [
            f'<data kind="message" from="{html.escape(m.sender)}" type="{m.type.value}">{html.escape(m.body)}</data>'
            for m in msgs
        ]
        return "\n".join(parts)

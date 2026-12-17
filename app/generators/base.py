from typing import Protocol, TypedDict


class CaptionDraft(TypedDict):
    platform: str
    text: str


class CaptionGenerator(Protocol):
    def generate(self, markdown: str) -> list[CaptionDraft]:
        """Generate drafts without saving or publishing them."""
        ...

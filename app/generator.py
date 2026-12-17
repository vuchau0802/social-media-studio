from app.generators.base import CaptionDraft, CaptionGenerator
from app.generators.template import TemplateCaptionGenerator


def generate_variants(
    markdown: str,
    *,
    generator: CaptionGenerator | None = None,
) -> list[CaptionDraft]:
    provider = generator if generator is not None else TemplateCaptionGenerator()
    return provider.generate(markdown)

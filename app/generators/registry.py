from app.config import (
    load_caption_generator_name,
    load_gemini_settings,
)
from app.generators.base import CaptionGenerator
from app.generators.gemini import GeminiCaptionGenerator
from app.generators.template import TemplateCaptionGenerator


def get_caption_generator() -> tuple[str, CaptionGenerator]:
    name = load_caption_generator_name()

    if name == "gemini":
        settings = load_gemini_settings()
        return (
            f"gemini:{settings.model}",
            GeminiCaptionGenerator(settings),
        )

    return "template", TemplateCaptionGenerator()
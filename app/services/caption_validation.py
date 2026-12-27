from app.profiles import validate_variant
from app.generators.grounding import validate_numeric_grounding
from app.generators.caption_safety import validate_caption_safety


def validate_caption(post: dict, platform: str, text: str) -> list[str]:
    errors = validate_variant(platform, text)
    errors.extend(validate_numeric_grounding(post["markdown"], text))
    errors.extend(validate_caption_safety(
        post["markdown"], text, source_url=post.get("source_url"),
    ))
    return errors

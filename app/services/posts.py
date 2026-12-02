from app.repositories.posts import find_post, insert_post
from app.services.url_ingestion import fetch_post_url

class PostNotFoundError(LookupError):
    pass


def require_post(post_id: int) -> dict:
    post = find_post(post_id)

    if post is None:
        raise PostNotFoundError("Post not found.")

    return post

def create_stored_post(markdown: str) -> int:
    if not markdown.strip():
        raise ValueError("Markdown must contain text.")

    return insert_post(markdown)


def create_post_from_url(url: str) -> int:
    source = fetch_post_url(url)
    return insert_post(source.markdown, source.source_url)

from fastapi import APIRouter, HTTPException, Query
from app.services.posts import create_post_from_url, create_stored_post, require_post
from app.repositories.posts import list_posts
from app.services.url_ingestion import SourceFetchError
from app.schemas import PostCreate

router = APIRouter(prefix="/posts", tags=["posts"])


@router.post("", status_code=201)
def create_post(post: PostCreate):
    try:
        if post.markdown is not None:
            post_id = create_stored_post(post.markdown)
        else:
            post_id = create_post_from_url(str(post.url))
    except SourceFetchError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error

    return {"id": post_id}

@router.get("")
def get_posts(
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    return list_posts(limit=limit, offset=offset)

@router.get("/{post_id}")
def get_post(post_id: int):
    return require_post(post_id)

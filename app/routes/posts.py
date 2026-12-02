from fastapi import APIRouter, HTTPException
from app.services.posts import create_post_from_url, create_stored_post, require_post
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


@router.get("/{post_id}")
def get_post(post_id: int):
    return require_post(post_id)

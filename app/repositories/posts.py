from app.database import connect_db


def insert_post(markdown: str, source_url: str | None = None) -> int:
    with connect_db() as connection:
        with connection:
            result = connection.execute(
                "INSERT INTO posts (markdown, source_url) VALUES (?, ?)",
                (markdown, source_url),
            )
            return result.lastrowid


def find_post(post_id: int) -> dict | None:
    with connect_db() as connection:
        row = connection.execute(
            "SELECT id, markdown, source_url FROM posts WHERE id = ?",
            (post_id,),
        ).fetchone()

    if row is None:
        return None

    return {"id": row[0], "markdown": row[1], "source_url": row[2]}

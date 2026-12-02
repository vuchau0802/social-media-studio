from app.database import connect_db
import sqlite3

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

def list_posts(*, limit: int = 20, offset: int = 0) -> list[dict]:
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError(
            "Limit must be 1-100 and offset must be non-negative."
        )

    with connect_db() as connection:
        connection.row_factory = sqlite3.Row

        rows = connection.execute(
            """
            SELECT id, source_url, substr(markdown, 1, 160) AS preview
            FROM posts
            ORDER BY id DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()

    return [dict(row) for row in rows]
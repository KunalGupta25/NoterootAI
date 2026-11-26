import logging
import re
from datetime import datetime, timezone

from core.neo4j_driver import neo4j
from services.vector_store import vector_store

logger = logging.getLogger(__name__)

WIKI_LINK_PATTERN = re.compile(r"\[\[(.*?)\]\]")
MAX_LINKS_PER_NOTE = 200
MAX_LINK_TITLE_LENGTH = 300


def now() -> datetime:
    return datetime.now(timezone.utc)


def extract_link_titles(content: str) -> list[str]:
    titles: list[str] = []
    seen: set[str] = set()
    for raw in WIKI_LINK_PATTERN.findall(content or ""):
        title = raw.strip()[:MAX_LINK_TITLE_LENGTH]
        if title and title not in seen:
            seen.add(title)
            titles.append(title)
        if len(titles) >= MAX_LINKS_PER_NOTE:
            break
    return titles


async def sync_note(note: dict, update_links: bool = False) -> None:
    if neo4j.driver is None:
        return
    async with neo4j.session() as session:
        await session.run(
            "MERGE (n:Note {id: $id, userId: $user_id}) SET n.title = $title",
            id=note["_id"],
            title=note["title"],
            user_id=note["userId"],
        )
        if not update_links:
            return
        await session.run(
            "MATCH (n:Note {id: $id, userId: $user_id})-[r:LINKS_TO]->() DELETE r",
            id=note["_id"],
            user_id=note["userId"],
        )
        titles = extract_link_titles(note.get("content", ""))
        if not titles:
            return
        await session.run(
            """
            MATCH (source:Note {id: $id, userId: $user_id})
            UNWIND $titles AS title
            MERGE (target:Note {title: title, userId: $user_id})
            ON CREATE SET target.id = randomUUID()
            MERGE (source)-[:LINKS_TO]->(target)
            """,
            id=note["_id"],
            user_id=note["userId"],
            titles=titles,
        )


async def safe_sync_note(note: dict, update_links: bool = False) -> None:
    """The graph is a derived index: a graph outage must never fail saving the note itself."""
    try:
        await sync_note(note, update_links=update_links)
    except Exception:
        logger.warning("Graph sync skipped for note %s", note.get("_id"), exc_info=True)


async def delete_note_from_graph(note_id: str, user_id: str) -> None:
    """Remove the note node together with every embedded chunk of its text."""
    try:
        await vector_store.delete_note(user_id, note_id)
    except Exception:
        logger.warning("Graph delete skipped for note %s", note_id, exc_info=True)

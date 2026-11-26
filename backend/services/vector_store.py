import logging
import re

from core.neo4j_driver import neo4j

logger = logging.getLogger(__name__)


def _candidate_limit(top_k: int) -> int:
    """The vector index is shared by all users, so over-fetch and keep only the caller's chunks."""
    return min(max(top_k * 20, 100), 1000)


class VectorStore:
    """Store note embeddings in Neo4j, alongside the existing note graph.

    Every chunk carries the owner's ``userId`` and every query filters on it, so one user can
    never read, overwrite or delete another user's embeddings.
    """

    def __init__(self):
        self._ensured_collections: set[str] = set()
        self._use_procedure_search: bool = False

    @staticmethod
    def _identifier(collection: str, prefix: str) -> str:
        value = re.sub(r"[^A-Za-z0-9]", "_", collection).strip("_")
        if not value:
            raise ValueError("Vector collection name is required")
        return f"{prefix}_{value}"

    def _index_name(self, collection: str) -> str:
        return self._identifier(collection, "vector")

    def _label(self, collection: str) -> str:
        return self._identifier(collection, "VectorChunk")

    async def ensure_collection(self, collection: str, dimensions: int) -> None:
        if collection in self._ensured_collections:
            return
        if neo4j.driver is None:
            raise RuntimeError("Graph database unavailable")
        if not 1 <= dimensions <= 4096:
            raise ValueError("Embedding dimensions must be between 1 and 4096")
        index = self._index_name(collection)
        label = self._label(collection)
        query = (
            f"CREATE VECTOR INDEX `{index}` IF NOT EXISTS "
            f"FOR (chunk:`{label}`) ON (chunk.embedding) "
            "OPTIONS {indexConfig: {`vector.dimensions`: "
            f"{dimensions}, `vector.similarity_function`: 'cosine'}}}}"
        )
        async with neo4j.session() as session:
            await session.run(query)
        self._ensured_collections.add(collection)

    async def ensure_schema(self) -> None:
        """Range indexes for the (userId, id) lookups every graph/vector query relies on."""
        if neo4j.driver is None:
            return
        statements = [
            "CREATE INDEX note_owner_id IF NOT EXISTS FOR (n:Note) ON (n.userId, n.id)",
            "CREATE INDEX note_owner_title IF NOT EXISTS FOR (n:Note) ON (n.userId, n.title)",
            "CREATE INDEX chunk_note_id IF NOT EXISTS FOR (c:NoteChunk) ON (c.noteId)",
        ]
        async with neo4j.session() as session:
            for statement in statements:
                await session.run(statement)

    async def migrate_legacy(self) -> dict[str, int]:
        """Idempotent clean-up of data written before chunks were tenant-scoped.

        1. Chunks inherit the owner of their parent note.
        2. Notes without an owner (created by the old unauthenticated /embed) are dropped with
           their chunks; they are derived data and are re-created on the next embed.
        3. Chunks whose note was deleted (the old delete left them searchable) are removed.
        """
        if neo4j.driver is None:
            return {}
        counts: dict[str, int] = {}
        async with neo4j.session() as session:
            result = await session.run(
                """
                MATCH (n:Note)-[:HAS_CHUNK]->(c:NoteChunk)
                WHERE c.userId IS NULL AND n.userId IS NOT NULL
                SET c.userId = n.userId
                RETURN count(c) AS count
                """
            )
            counts["chunks_backfilled"] = int((await result.single())["count"])

            result = await session.run("MATCH (n:Note) WHERE n.userId IS NULL RETURN count(n) AS count")
            counts["unowned_notes_removed"] = int((await result.single())["count"])
            if counts["unowned_notes_removed"]:
                await session.run(
                    """
                    MATCH (n:Note) WHERE n.userId IS NULL
                    OPTIONAL MATCH (n)-[:HAS_CHUNK]->(c:NoteChunk)
                    DETACH DELETE c, n
                    """
                )

            result = await session.run(
                "MATCH (c:NoteChunk) WHERE NOT ()-[:HAS_CHUNK]->(c) RETURN count(c) AS count"
            )
            counts["orphan_chunks_removed"] = int((await result.single())["count"])
            if counts["orphan_chunks_removed"]:
                await session.run("MATCH (c:NoteChunk) WHERE NOT ()-[:HAS_CHUNK]->(c) DETACH DELETE c")
        return counts

    async def get_note_embed_state(self, user_id: str, note_id: str) -> dict | None:
        if neo4j.driver is None:
            return None
        try:
            async with neo4j.session() as session:
                result = await session.run(
                    """
                    MATCH (note:Note {id: $note_id, userId: $user_id})
                    RETURN note.contentHash AS contentHash, note.embedKey AS embedKey
                    """,
                    note_id=note_id,
                    user_id=user_id,
                )
                record = await result.single()
                if not record:
                    return None
                return {"contentHash": record["contentHash"], "embedKey": record["embedKey"]}
        except Exception:
            return None

    async def clear_note(self, user_id: str, note_id: str, content_hash: str | None = None, embed_key: str | None = None) -> None:
        """Remove every chunk of a note (all collections) and record the new content hash."""
        if neo4j.driver is None:
            return
        async with neo4j.session() as session:
            await session.run(
                "MATCH (:Note {id: $note_id, userId: $user_id})-[:HAS_CHUNK]->(chunk:NoteChunk) DETACH DELETE chunk",
                note_id=note_id,
                user_id=user_id,
            )
            if content_hash:
                await session.run(
                    """
                    MERGE (note:Note {id: $note_id, userId: $user_id})
                    SET note.contentHash = $content_hash, note.embedKey = $embed_key
                    """,
                    note_id=note_id,
                    user_id=user_id,
                    content_hash=content_hash,
                    embed_key=embed_key,
                )

    async def upsert(
        self,
        collection: str,
        user_id: str,
        note_id: str,
        title: str,
        tags: list[str],
        documents: list[str],
        embeddings: list[list[float]],
        content_hash: str | None = None,
        embed_key: str | None = None,
    ) -> None:
        if len(documents) != len(embeddings):
            raise ValueError("Each document must have an embedding")
        if not documents:
            return
        await self.ensure_collection(collection, len(embeddings[0]))
        label = self._label(collection)
        items = [
            {"id": f"{user_id}:{note_id}_{index}", "content": document, "embedding": embedding}
            for index, (document, embedding) in enumerate(zip(documents, embeddings, strict=True))
        ]
        async with neo4j.session() as session:
            # Drop this note's chunks from every collection, so switching provider/model leaves no stale vectors.
            await session.run(
                "MATCH (:Note {id: $note_id, userId: $user_id})-[:HAS_CHUNK]->(chunk:NoteChunk) DETACH DELETE chunk",
                note_id=note_id,
                user_id=user_id,
            )
            await session.run(
                f"""
                MERGE (note:Note {{id: $note_id, userId: $user_id}})
                SET note.title = $title, note.contentHash = $content_hash, note.embedKey = $embed_key
                WITH note
                UNWIND $items AS item
                MERGE (chunk:NoteChunk:`{label}` {{id: item.id}})
                SET chunk.noteId = $note_id,
                    chunk.userId = $user_id,
                    chunk.title = $title,
                    chunk.tags = $tags,
                    chunk.content = item.content,
                    chunk.embedding = item.embedding
                MERGE (note)-[:HAS_CHUNK]->(chunk)
                """,
                note_id=note_id,
                user_id=user_id,
                title=title,
                tags=tags,
                items=items,
                content_hash=content_hash,
                embed_key=embed_key,
            )

    async def delete_note(self, user_id: str, note_id: str) -> None:
        """Delete a note's graph node together with all of its embedded text."""
        if neo4j.driver is None:
            return
        async with neo4j.session() as session:
            await session.run(
                """
                MATCH (n:Note {id: $note_id, userId: $user_id})
                OPTIONAL MATCH (n)-[:HAS_CHUNK]->(c:NoteChunk)
                DETACH DELETE c, n
                """,
                note_id=note_id,
                user_id=user_id,
            )

    async def search(self, collection: str, embedding: list[float], top_k: int, user_id: str) -> list[dict]:
        if neo4j.driver is None:
            raise RuntimeError("Graph database unavailable")
        if not embedding:
            return []
        index = self._index_name(collection)
        label = self._label(collection)
        await self.ensure_collection(collection, len(embedding))

        cypher_search_query = f"""
            MATCH (node:`{{label}}`)
            SEARCH node IN (
                VECTOR INDEX `{{index}}`
                FOR $embedding
                LIMIT $limit
            ) SCORE AS score
            WITH node, score
            WHERE node.userId = $user_id
            RETURN node[$note_id_property] AS note_id,
                   node[$title_property] AS title,
                   node[$content_property] AS content,
                   node[$tags_property] AS tags,
                   score
            ORDER BY score DESC
            LIMIT $top_k
        """.format(label=label, index=index)

        procedure_search_query = f"""
            CALL db.index.vector.queryNodes($index, $limit, $embedding)
            YIELD node, score
            WHERE node:`{label}` AND node.userId = $user_id
            RETURN node[$note_id_property] AS note_id,
                   node[$title_property] AS title,
                   node[$content_property] AS content,
                   node[$tags_property] AS tags,
                   score
            ORDER BY score DESC
            LIMIT $top_k
        """

        params = dict(
            limit=_candidate_limit(top_k),
            top_k=top_k,
            user_id=user_id,
            embedding=embedding,
            note_id_property="noteId",
            title_property="title",
            content_property="content",
            tags_property="tags",
        )

        async with neo4j.session() as session:
            if not self._use_procedure_search:
                try:
                    result = await session.run(cypher_search_query, **params)
                    return await result.data()
                except Exception as err:
                    err_msg = str(err).lower()
                    if (
                        "search" in err_msg
                        or "syntax" in err_msg
                        or "vector index" in err_msg
                        or "unknown clause" in err_msg
                        or "procedure" in err_msg
                    ):
                        self._use_procedure_search = True
                    else:
                        raise

            result = await session.run(procedure_search_query, index=index, **params)
            return await result.data()

    async def count_all(self) -> int:
        if neo4j.driver is None:
            return 0
        async with neo4j.session() as session:
            result = await session.run(
                "MATCH (chunk) WHERE 'NoteChunk' IN labels(chunk) RETURN count(chunk) AS count"
            )
            record = await result.single()
        return int(record["count"]) if record else 0


vector_store = VectorStore()

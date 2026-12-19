"""The settings assistant can explain Butler side chats and excerpt notes."""

from __future__ import annotations

from scripts.build_product_knowledge import ensure, source_digest, source_paths


def test_butler_side_chat_guidance_is_searchable_and_syncs(tmp_path, monkeypatch):
    ensure()
    from nebula.v3.knowledge_index import ChromaKnowledgeIndex
    from nebula.v3.product_knowledge import search_product_knowledge

    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    side = " ".join(
        str(row["text"])
        for row in search_product_knowledge(
            "Butler side chats branch from here start a side chat tabs"
        )
    )
    assert "Branch from here" in side
    notes = " ".join(
        str(row["text"])
        for row in search_product_knowledge(
            "Add to Butler note on selected text excerpt in Butler mode"
        )
    )
    assert "Operator's note on this excerpt" in notes

    index = ChromaKnowledgeIndex(tmp_path / "chroma")
    synced = index.sync_product_knowledge()
    assert synced["source_digest"] == source_digest(source_paths())
    assert (
        index._product_collection.metadata["source_digest"] == synced["source_digest"]
    )

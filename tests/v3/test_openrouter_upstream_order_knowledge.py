"""The settings assistant can find the OpenRouter preferred upstream order."""

from __future__ import annotations

from scripts.build_product_knowledge import ensure, source_digest, source_paths


def test_upstream_order_guidance_is_searchable_and_syncs(tmp_path, monkeypatch):
    ensure()
    from nebula.v3.knowledge_index import ChromaKnowledgeIndex
    from nebula.v3.product_knowledge import search_product_knowledge

    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    content = " ".join(
        str(row["text"])
        for row in search_product_knowledge(
            "preferred OpenRouter upstream order openrouter_provider_order"
        )
    )
    assert "openrouter_provider_order" in content
    assert "PATCH /api/v1/providers/{id}" in content

    index = ChromaKnowledgeIndex(tmp_path / "chroma")
    synced = index.sync_product_knowledge()
    assert synced["source_digest"] == source_digest(source_paths())
    assert (
        index._product_collection.metadata["source_digest"] == synced["source_digest"]
    )

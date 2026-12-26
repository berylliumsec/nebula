"""The assistant can explain how to end a notebook cell that keeps running."""

from nebula.v3.product_knowledge import (
    packaged_product_passages,
    search_product_knowledge,
)


def test_bundled_guidance_explains_restarting_a_busy_notebook_kernel(monkeypatch):
    from scripts.build_product_knowledge import ensure, source_digest, source_paths

    ensure()
    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    digest, _ = packaged_product_passages()
    assert digest == source_digest(source_paths())
    for question in (
        "How do I stop a notebook cell that keeps running after Interrupt?",
        "Can Butler restart a notebook kernel while a cell is running?",
    ):
        matches = search_product_knowledge(question)
        assert any("End cell and restart" in item["text"] for item in matches), question

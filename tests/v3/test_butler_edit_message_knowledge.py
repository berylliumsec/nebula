"""The settings assistant can explain and open Butler message editing."""

from nebula.v3.knowledge_index import ChromaKnowledgeIndex
from nebula.v3.product_knowledge import search_product_knowledge
from nebula.v3.settings_assistant_tools import catalog, open_destination, open_setting
from scripts.build_product_knowledge import ensure, source_digest, source_paths


def test_butler_edit_message_guidance_is_discoverable_and_synced(tmp_path, monkeypatch):
    ensure()
    entry = next(item for item in catalog()["destinations"] if item["id"] == "butler-threads")
    assert "edit Butler message" in entry["aliases"]
    assert entry["path"] == "/butler?tab=threads"
    assert open_destination({"destination_id": entry["id"]})["client_action"] == {
        "kind": "navigate",
        "destination_id": "butler-threads",
    }
    assert open_setting({"setting_id": "butler-edit-message"})["client_action"] == {
        "kind": "open_setting",
        "setting_id": "butler-edit-message",
    }

    monkeypatch.setattr("nebula.v3.product_knowledge._dense_query", lambda _: None)
    matches = search_product_knowledge("Edit a Butler message Send edited message Butler Threads")
    assert any("Send edited message" in str(item["text"]) for item in matches)
    index = ChromaKnowledgeIndex(tmp_path / "chroma")
    synced = index.sync_product_knowledge()
    assert synced["source_digest"] == source_digest(source_paths())
    assert index._product_collection.metadata["source_digest"] == synced["source_digest"]

"""Project Notes paging against a Core that lists notes by position."""

from __future__ import annotations

import asyncio

from nebula.terminal.notes import NotesScreen, ProjectNotes
from nebula.terminal.transport import ApiError
from nebula.terminal.tui import TuiUI


class NotesCore:
    def __init__(self, count: int) -> None:
        self.rows = [self.note(f"n{index}") for index in range(count)]

    @staticmethod
    def note(identifier, **values):
        return {
            "id": identifier,
            "engagement_id": "project-a",
            "observation_type": "note",
            "revision": 1,
            "title": identifier,
            "body": "",
            **values,
        }

    async def request(self, method, path, **kwargs):
        if path == "observations" and method == "POST":
            self.rows.append(self.note("created", **kwargs["json"]))
            return self.rows[-1]
        if path == "observations":
            offset = kwargs["params"]["offset"]
            return self.rows[offset : offset + kwargs["params"]["limit"]]
        identifier = path.split("/")[1]
        if path.endswith("dependencies"):
            return {"deletable": True}
        if method == "DELETE":
            self.rows = [row for row in self.rows if row["id"] != identifier]
            return None
        for row in self.rows:
            if row["id"] == identifier:
                return row
        raise ApiError("Not found", 404)


def test_load_more_after_a_delete_or_create_lists_every_note_once() -> None:
    async def run() -> None:
        core = NotesCore(150)
        ui = TuiUI()
        screen = NotesScreen(ui, "Project A", ProjectNotes(core, "project-a"))
        ui._modal_container = screen.container
        ui._modal_visible = True

        async def delete() -> None:
            await screen.request_delete()
            await screen.delete()

        async def create() -> None:
            await screen.new()
            screen.title.text = "Created here"
            assert await screen.save()

        await screen.refresh()
        await delete()
        # A note created here is last in Core, so deleting it moves no other.
        await create()
        await delete()
        await create()
        await screen.load_more()

        shown = [row["id"] for row in screen.rows]
        assert sorted(shown) == sorted(row["id"] for row in core.rows)
        assert not screen.more

    asyncio.run(run())

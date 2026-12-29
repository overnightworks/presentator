"""Print the talk socket's frames as an OpenAPI document.

`openapi-typescript` turns it into the overlay's `talk-frames.ts`.
"""

from __future__ import annotations

import json
import sys

from pydantic import TypeAdapter

from presentator.api.copresenter_talk_frames import DownFrame, UpFrame


def main() -> None:
    """Write the document to standard output."""
    _, schemas = TypeAdapter.json_schemas(
        [
            ("up", "validation", TypeAdapter(UpFrame)),
            ("down", "serialization", TypeAdapter(DownFrame)),
        ],
        ref_template="#/components/schemas/{model}",
    )
    document = {
        "openapi": "3.1.0",
        "info": {"title": "The talk socket's frames", "version": "1"},
        "paths": {},
        "components": {"schemas": schemas["$defs"]},
    }
    sys.stdout.write(json.dumps(document))


if __name__ == "__main__":
    main()

"""Fetch unfiltered payloads before instagrapi's typed models discard unknown fields.

Keep request parameters aligned with instagrapi 3.2.15's story/Note mixins.
These are read requests only; neither helper updates a seen timestamp.
"""

from __future__ import annotations

import json

from instagrapi import config
from instagrapi.mixins.note import (
    INBOX_TRAY_CLIENT_DOC_ID,
    INBOX_TRAY_FRIENDLY_NAME,
    INBOX_TRAY_ROOT_FIELD,
    NoteMixin,
)


def story_items(client, user_id: str) -> list[dict]:
    response = client.private_request(
        f"feed/user/{int(user_id)}/story/",
        params={"supported_capabilities_new": json.dumps(config.SUPPORTED_CAPABILITIES)},
    )
    return (response.get("reel") or {}).get("items") or []


def note_items(client) -> list[dict]:
    response = client.private_graphql_query_request(
        friendly_name=INBOX_TRAY_FRIENDLY_NAME,
        root_field_name=INBOX_TRAY_ROOT_FIELD,
        variables={
            "should_fetch_friend_map_user": True,
            "should_fetch_friend_map_entrypoint": False,
            "should_fetch_comment_info": False,
            "request": {
                "include_quicksnap_pog": False,
                "include_friend_map_pog": False,
                "inbox_tray_item_ids_on_client": [],
            },
            "is_saved_media_on_map_enabled": False,
            "is_location_likes_v2_enabled": True,
        },
        client_doc_id=INBOX_TRAY_CLIENT_DOC_ID,
        priority="u=3, i",
    )
    return NoteMixin._inbox_tray_from_graphql_result(response).get("inbox_tray_items") or []

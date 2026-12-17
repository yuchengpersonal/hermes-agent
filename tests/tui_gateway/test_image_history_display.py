"""Native image history projection regression for #120083."""

import base64

from tui_gateway import server


def test_verified_native_image_history_reconciles_without_inline_payload(tmp_path):
    image = tmp_path / "sample shot.png"
    image.write_bytes(b"image bytes")
    url = "data:image/png;base64," + base64.b64encode(image.read_bytes()).decode()
    path = str(image)
    parts = [{"type": "image_url", "image_url": {"url": url}}]
    legacy = [{"type": "text", "text": f"Caption\n\n[Image attached at: {path}]"}, *parts,
              {"type": "text", "text": "<memory-context>private recall</memory-context>"}]
    current = [{"type": "text", "text": f"Caption\n@image:`{path}`"}, *parts]
    history = [{"role": "user", "content": legacy}, {"role": "assistant", "content": "Done"},
               {"role": "user", "content": current}]

    displayed = server._history_to_messages(history)
    assert displayed == [{"role": "user", "text": f"Caption\n\n@image:`{path}`"},
                         {"role": "assistant", "text": "Done"},
                         {"role": "user", "text": f"Caption\n@image:`{path}`"}]
    assert history[0]["content"] is legacy
    assert history[2]["content"] is current


def test_flattened_screenshot_placeholder_still_projects(tmp_path):
    """The store's text-only projection appends one `[screenshot]` per image part; those rows must project too."""
    image = tmp_path / "sample shot.png"
    image.write_bytes(b"image bytes")
    url = "data:image/png;base64," + base64.b64encode(image.read_bytes()).decode()
    path = str(image)
    parts = [{"type": "image_url", "image_url": {"url": url}}]
    legacy = [{"type": "text", "text": f"Caption\n\n[Image attached at: {path}]\n[screenshot]"}, *parts]
    current = [{"type": "text", "text": f"Caption\n@image:`{path}`\n[screenshot]"}, *parts]
    history = [{"role": "user", "content": legacy}, {"role": "user", "content": current}]

    displayed = server._history_to_messages(history)
    assert displayed == [{"role": "user", "text": f"Caption\n\n@image:`{path}`"},
                         {"role": "user", "text": f"Caption\n@image:`{path}`"}]


def test_injected_context_part_is_not_shown_as_the_users_text(tmp_path):
    """Regression for #171585: a pre_llm_call/memory injection appended to a multimodal turn is
    model-facing context, not the user's words; the typed_ask stamp says what they typed."""
    image = tmp_path / "shot.png"
    image.write_bytes(b"image bytes")
    url = "data:image/png;base64," + base64.b64encode(image.read_bytes()).decode()
    ask = f"Caption\n\n[Image attached at: {image}]"
    injected = "PLUGIN CONTEXT: " + "x" * 200
    parts_row = {"role": "user",
                 "content": [{"type": "text", "text": ask},
                             {"type": "image_url", "image_url": {"url": url}},
                             {"type": "text", "text": injected}],
                 "display_metadata": {"typed_ask": ask}}
    flat_row = {"role": "user", "content": ask + "\n[screenshot]\n" + injected,
                "display_metadata": {"typed_ask": ask}}

    displayed = server._history_to_messages([parts_row, flat_row])
    assert displayed[0]["text"] == f"Caption\n\n@image:{image}"
    assert displayed[1]["text"] == ask
    assert all(injected not in message["text"] for message in displayed)


def test_screenshot_placeholder_without_image_part_stays_unprojected(tmp_path):
    """Text-only rows carry no inline payload to verify against, so they keep whatever was stored."""
    image = tmp_path / "shot.png"
    image.write_bytes(b"image bytes")
    row = {"role": "user", "content": [{"type": "text", "text": f"Caption\n@image:{image}\n[screenshot]"}]}
    assert server._history_to_messages([row])[0]["text"] == f"Caption\n@image:{image}\n[screenshot]"


def test_unavailable_or_mismatched_image_keeps_inline_payload(tmp_path):
    image = tmp_path / "shot.png"
    image.write_bytes(b"new bytes")
    url = "data:image/png;base64," + base64.b64encode(b"old bytes").decode()
    parts = [{"type": "text", "text": f"Caption\n@image:{image}"},
             {"type": "image_url", "image_url": {"url": url}}]
    row = {"role": "user", "content": parts}
    assert url in server._history_to_messages([row])[0]["text"]
    image.unlink()
    assert url in server._history_to_messages([row])[0]["text"]

from text_analysis.analysis.inputs import build


class Store:
    def __init__(self):
        self.doc = dict(
            sha256="a" * 64,
            parser_id="text_analysis.layout",
            parser_version="1",
            state="complete",
            payload_sha256="b" * 64,
            pages=[
                {
                    "page_number": 1,
                    "blocks": [
                        {"type": "heading", "order": 1, "text": "Research"},
                        {"type": "caption", "order": 2, "text": "\ufffd坏"},
                        {
                            "type": "figure",
                            "order": 3,
                            "purpose": "figure",
                            "status": "ok",
                            "evidence_id": "img",
                            "image_sha256": "c" * 64,
                            "labels": {"title": [1]},
                        },
                    ],
                }
            ],
        )

    def query(self, digest, **kw):
        assert digest == "a" * 64 and kw["parser_version"] == "1"
        return self.doc

    def image(self, evidence_id, *, content=False) -> dict:
        raise ValueError("hash mismatch")


def test_evidence_uses_exact_document_and_excludes_broken_images_and_text():
    store = Store()
    identity, refs, assets, warnings = build(store, "a" * 64, version="1")
    assert identity["payload_sha256"] == "b" * 64
    assert list(refs) == ["T001"] and refs["T001"]["order"] == 1
    assert not assets
    assert [w["reason"] for w in warnings] == ["unreadable_text", "ValueError"]
    store.doc["state"] = "partial"
    try:
        build(store, "a" * 64, version="1")
    except ValueError:
        pass
    else:
        raise AssertionError("partial allowed")


def test_cross_identity_asset_rejected():
    store = Store()
    store.image = lambda *a, **kw: dict(
        sha256="d" * 64,
        parser_id="text_analysis.layout",
        parser_version="2",
        page_number=1,
        block_order=3,
        image_sha256="c" * 64,
        content=b"bytes",
    )
    _, refs, assets, warnings = build(store, "a" * 64, version="1")
    assert not assets and "F001" not in refs
    assert warnings[-1]["reason"] == "image_reference_mismatch"

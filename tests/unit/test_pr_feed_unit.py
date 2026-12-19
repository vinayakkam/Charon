from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from charon.api.app import create_app, valid_signature
from charon.bot import embeds
from charon.db.session import create_engine
from charon.services.pr_feed import build_event, excerpt, pr_state, transition

SECRET = "s3cret"


def pr(**kw: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "number": 42, "title": "Add hybrid retrieval", "state": "open", "draft": False,
        "merged_at": None, "html_url": "https://github.com/v/charon/pull/42",
        "user": {"login": "khushi-dn", "avatar_url": "https://a/k",
                 "html_url": "https://github.com/khushi-dn"},
        "head": {"ref": "feat/retrieval"}, "base": {"ref": "main"},
        "additions": 412, "deletions": 88, "changed_files": 9,
        "requested_reviewers": [{"login": "likhith"}],
        "body": "<!-- template -->\n## Summary\nAdds **hybrid** retrieval with "
                "[RRF](https://x).\n- [x] tests\n![img](https://i)",
        "created_at": "2026-12-18T10:00:00Z", "updated_at": "2026-12-18T10:00:00Z",
    }  # fmt: skip
    values.update(kw)
    return values


@pytest.mark.parametrize(
    ("data", "state"),
    [({}, "open"), ({"draft": True}, "draft"), ({"state": "closed"}, "closed"),
     ({"state": "closed", "merged_at": "2026-12-19T00:00:00Z"}, "merged"),
     ({"merged": True}, "merged")],
)  # fmt: skip
def test_pr_state(data: dict[str, Any], state: str) -> None:
    assert pr_state(pr(**data)) == state


@pytest.mark.parametrize(
    ("old", "new", "hint", "event"),
    [
        (None, "open", None, "opened"),
        (None, "draft", None, None),  # drafts wait until ready
        (None, "merged", None, "merged"),  # opened and merged between polls
        (None, "closed", None, None),
        ("draft", "open", None, "ready"),
        ("open", "merged", None, "merged"),
        ("draft", "merged", None, "merged"),
        ("open", "closed", None, "closed"),
        ("closed", "open", None, "reopened"),
        ("open", "open", None, None),  # nothing changed: nothing posted
        ("open", "open", "review_requested", "review"),
        ("open", "draft", None, None),
    ],
)
def test_transitions(old: str | None, new: str, hint: str | None, event: str | None) -> None:
    assert transition(old, new, hint) == event  # type: ignore[arg-type]


def test_excerpt_strips_templates_and_markup() -> None:
    assert excerpt(pr()["body"]) == "Summary Adds hybrid retrieval with RRF. tests"
    assert excerpt(None) == ""
    long = excerpt("word " * 200)
    assert len(long) <= 220 and long.endswith("…")


def _sign(body: bytes) -> str:
    return "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


def test_signature() -> None:
    body = b'{"a":1}'
    assert valid_signature(SECRET, body, _sign(body))
    assert not valid_signature(SECRET, body, _sign(b"tampered"))
    assert not valid_signature(SECRET, body, None)
    assert not valid_signature(SECRET, body, "sha1=abc")


class _Webhook:
    def __init__(self, *, secret: str | None = SECRET) -> None:
        self.queued: list[dict[str, Any]] = []
        self.seen: set[str] = set()

        async def enqueue(payload: dict[str, Any]) -> None:
            self.queued.append(payload)

        async def first(delivery: str) -> bool:
            new = delivery not in self.seen
            self.seen.add(delivery)
            return new

        engine = create_engine("postgresql+asyncpg://x:y@127.0.0.1:1/z")
        self.client = TestClient(create_app(engine, webhook_secret=secret, enqueue_pr=enqueue,
                                            first_delivery=first))  # fmt: skip

    def send(self, event: str, payload: dict[str, Any], *, delivery: str = "d1",
             signature: str | None = None) -> Any:  # fmt: skip
        body = json.dumps(payload).encode()
        return self.client.post("/webhooks/github", content=body, headers={
            "x-github-event": event, "x-github-delivery": delivery,
            "x-hub-signature-256": signature or _sign(body), "content-type": "application/json",
        })  # fmt: skip


def test_webhook_off_without_secret() -> None:
    assert _Webhook(secret=None).send("ping", {}).status_code == 404


def test_webhook_rejects_bad_signature() -> None:
    hook = _Webhook()
    response = hook.send("pull_request", {"action": "opened"}, signature="sha256=00")
    assert response.status_code == 401 and hook.queued == []


def test_webhook_ping_and_queue_and_duplicate() -> None:
    hook = _Webhook()
    assert hook.send("ping", {"zen": "hi"}).json() == {"status": "pong"}
    payload = {"action": "opened", "pull_request": pr(), "repository": {"full_name": "v/charon"},
               "sender": {"login": "khushi-dn"}}  # fmt: skip
    first = hook.send("pull_request", payload, delivery="abc")
    assert first.status_code == 202
    assert hook.queued[0]["repo"] == "v/charon" and hook.queued[0]["actor"] == "khushi-dn"
    again = hook.send("pull_request", payload, delivery="abc")
    assert again.json() == {"status": "duplicate"} and len(hook.queued) == 1


def test_webhook_ignores_other_events() -> None:
    hook = _Webhook()
    assert hook.send("push", {"ref": "main"}, delivery="p1").json() == {"status": "ignored"}
    labeled = {"action": "labeled", "pull_request": pr(), "repository": {"full_name": "v/c"}}
    assert hook.send("pull_request", labeled, delivery="p2").json() == {"status": "ignored"}
    assert hook.queued == []


def test_pr_card_full(now: datetime, golden: Any) -> None:
    event = build_event("opened", "v/charon", pr())
    embed = embeds.pr_card(event)
    golden("pr_opened", embed.to_dict())
    assert embed.author.name == "khushi-dn opened a pull request"
    assert embed.colour == embeds.Color.PR_OPEN
    assert [f.name for f in embed.fields] == ["Repository", "Branch", "Changes", "Reviewers"]
    assert embed.fields[2].value == "+412 \u221288\n9 files"


def test_pr_card_compact_merge(now: datetime, golden: Any) -> None:
    merged = pr(state="closed", merged_at="2026-12-19T09:00:00Z", merged_by={"login": "likhith"})
    event = build_event("merged", "v/charon", merged, reply_to=(1, 2))
    embed = embeds.pr_card(event, compact=True)
    golden("pr_merged_reply", embed.to_dict())
    assert embed.author.name == "likhith merged a pull request"
    assert embed.colour == embeds.Color.PR_MERGED
    assert embed.description == "Merged into `main` in [charon](https://github.com/v/charon)."
    assert embed.fields == []


def test_webhook_rejects_oversized_payload() -> None:
    hook = _Webhook()
    response = hook.client.post(
        "/webhooks/github",
        content=b"x",
        headers={"content-length": str(11 * 1024 * 1024), "x-github-event": "ping"},
    )
    assert response.status_code == 413

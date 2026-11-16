"""Check the SDK surface directly against the specification."""

from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from generate_resources import validate_client_resources
from resource_map import camel_to_snake, description, display_name, resource_key, resource_order

ROOT = Path(__file__).resolve().parents[1]


def test_generated_surface(client):
    spec = json.loads((ROOT / "openapi.json").read_text())
    tagged = [
        operation
        for path_item in spec["paths"].values()
        for method, operation in path_item.items()
        if method in {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
        and operation.get("tags")
    ]
    seen = 0
    for operation in tagged:
        for tag in operation["tags"]:
            resource = getattr(client, resource_key(tag))
            name = camel_to_snake(operation["operationId"])
            assert callable(getattr(resource, name))
            assert callable(getattr(resource, "a" + name))
        seen += 1
    assert seen == len(tagged)


@pytest.mark.parametrize("tag, expected", [
    ("Comment Automations", "comment_automations"),
    ("API Keys", "api_keys"),
    ("Profiles", "profiles"),
    ("123 strange--tag!", "_123_strange_tag"),
    ("class", "class_"),
    ("!!!", "resource"),
])
def test_resource_key(tag, expected):
    assert resource_key(tag) == expected
    assert resource_key(tag).isidentifier()


def test_resource_order_and_descriptions():
    spec = {
        "tags": [{"name": "Unused"}, {"name": "New", "description": "First sentence. Second sentence."}],
        "paths": {"/test": {"get": {"tags": ["Undeclared", "New", "Posts", "Profiles"]}}},
    }
    assert resource_order(spec) == [
        ("Profiles", "profiles"), ("Posts", "posts"), ("New", "new"), ("Undeclared", "undeclared"),
    ]
    assert description(spec, "New") == "First sentence"
    assert description(spec, "Profiles") == "Manage PostZen profiles"
    assert description(spec, "Undeclared") == "Undeclared"
    assert display_name("Connect") == "Connect (OAuth)"
    assert camel_to_snake("class") == "class_"
    assert camel_to_snake("getAPIKey") == "get_api_key"


def test_untagged_operations_fail_together():
    spec = {"paths": {
        "/one": {"get": {"operationId": "one"}},
        "/two": {"post": {"operationId": "two", "tags": []}},
    }}
    with pytest.raises(SystemExit) as exc:
        resource_order(spec)
    assert "GET /one (one)" in str(exc.value)
    assert "POST /two (two)" in str(exc.value)


def test_resource_key_collisions_fail():
    with pytest.raises(SystemExit, match="Resource key collision"):
        resource_order({"paths": {"/test": {"get": {"tags": ["A B", "A-B"]}}}})


@pytest.mark.parametrize("key", ["timeout", "base_url", "rate_limit_info"])
def test_client_attribute_collisions_fail(key):
    with pytest.raises(SystemExit, match=key):
        validate_client_resources(ROOT, [key])


@respx.mock
@pytest.mark.parametrize("is_async", [False, True])
async def test_generated_patch_with_inline_response(client, base_url, is_async):
    response = {"contact": {"id": "contact_123", "name": "Updated"}}
    route = respx.patch(f"{base_url}/v1/contacts/contact_123").mock(
        return_value=httpx.Response(200, json=response)
    )
    if is_async:
        result = await client.contacts.aupdate_contact("contact_123", name="Updated")
    else:
        result = client.contacts.update_contact("contact_123", name="Updated")
    assert result == response
    assert json.loads(route.calls[0].request.content)["name"] == "Updated"
    assert route.calls[0].request.headers["Authorization"] == "Bearer postzen_test_key"


@respx.mock
@pytest.mark.parametrize("is_async", [False, True])
async def test_get_post_returns_raw_dict(client, base_url, api_post_payload, is_async):
    # Regression: 2.0.0 called dict[str, Any].model_validate() here and raised AttributeError.
    respx.get(f"{base_url}/v1/posts/post_123").mock(
        return_value=httpx.Response(200, json={"post": api_post_payload})
    )
    result = await client.posts.aget_post("post_123") if is_async else client.posts.get_post("post_123")
    assert result == {"post": api_post_payload}


@respx.mock
def test_delete_post_returns_raw_dict(client, base_url):
    respx.delete(f"{base_url}/v1/posts/post_123").mock(
        return_value=httpx.Response(200, json={"success": True})
    )
    assert client.posts.delete_post("post_123") == {"success": True}


@respx.mock
@pytest.mark.parametrize(
    "method, path, call, expected",
    [
        ("patch", "/v1/contacts/contact_123", lambda c: c.contacts.update_contact("contact_123", name="Ada"), {"name": "Ada"}),
        ("put", "/v1/posts/post_123", lambda c: c.posts.update_post("post_123", title="Renamed"), {"title": "Renamed"}),
        (
            "patch",
            "/v1/comment-automations/auto_123",
            lambda c: c.comment_automations.update_comment_automation("auto_123", name="Renamed"),
            {"name": "Renamed"},
        ),
    ],
)
def test_partial_updates_send_only_explicit_fields(client, base_url, method, path, call, expected):
    # Regression: spec defaults (isBlocked=false, content="", keywords=[]...) used to be
    # sent on every update, overwriting stored values the caller never mentioned.
    route = getattr(respx, method)(f"{base_url}{path}").mock(return_value=httpx.Response(200, json={}))
    # The empty body fails typed-response validation; only the outgoing payload matters here.
    with contextlib.suppress(ValidationError):
        call(client)
    assert json.loads(route.calls[0].request.content) == expected


def _comment_automation(**overrides):
    automation = {
        "id": "ca_1",
        "accountId": "acc_1",
        "profileId": "prof_1",
        "name": "Guide",
        "trigger": "comment",
        "keywords": ["guide"],
        "matchMode": "contains",
        "excludeKeywords": [],
        "typoTolerance": False,
        "dmMessage": "Here it is",
        "dmMessageVariations": [],
        "buttons": [],
        "commentReplyVariations": [],
        "dmDelaySeconds": 0,
        "commentReplyDelaySeconds": 0,
        "isActive": True,
        "linkTracking": False,
        "platform": "instagram",
        "alsoMatchInDms": False,
        "stats": {"totalTriggered": 0, "totalSent": 0, "totalFailed": 0},
        "createdAt": "2026-11-01T00:00:00Z",
        "updatedAt": "2026-11-01T00:00:00Z",
        "audience": {"followerStatus": "any"},
        "actions": {"likeComment": False, "hideComment": False},
        "repeatPolicy": {"mode": "once"},
        "activatedAt": "2026-11-01T00:00:00Z",
        "openingDm": None,
        "emailCapture": None,
        "followUp": None,
    }
    automation.update(overrides)
    return {"message": "ok", "automation": automation}


def test_comment_automation_accepts_null_nullable_fields():
    from postzen.models import CommentAutomationResponse

    automation = CommentAutomationResponse.model_validate(_comment_automation()).automation
    assert automation.openingDm is None
    assert automation.emailCapture is None
    assert automation.followUp is None


def test_comment_automation_accepts_nullable_fields_as_objects():
    from postzen.models import CommentAutomationResponse

    automation = CommentAutomationResponse.model_validate(
        _comment_automation(
            openingDm={"message": "Tap below", "buttonLabel": "Send me the link"},
            emailCapture={},
            followUp={
                "delaySeconds": 7200,
                "buttons": [{"type": "url", "title": "Open", "url": "https://example.com"}],
            },
        )
    ).automation
    assert automation.openingDm is not None
    assert automation.openingDm.buttonLabel == "Send me the link"
    assert automation.emailCapture is not None and automation.emailCapture.retryMessage
    assert automation.followUp is not None and automation.followUp.delaySeconds == 7200
    assert automation.followUp.message


def test_comment_automation_still_requires_nullable_fields():
    from postzen.models import CommentAutomationResponse

    payload = _comment_automation()
    del payload["automation"]["followUp"]
    with pytest.raises(ValidationError):
        CommentAutomationResponse.model_validate(payload)


def test_every_spec_nullable_property_allows_none():
    from generate_models import apply_nullable_fixes, nullable_properties

    source = (ROOT / "src" / "postzen" / "models" / "_generated" / "models.py").read_text()
    pairs = nullable_properties(json.loads((ROOT / "openapi.json").read_text()))
    assert ("CommentAutomation", "emailCapture") in pairs
    fixed, count = apply_nullable_fixes(source, pairs)
    assert count == 0
    assert fixed == source


def test_nullable_fix_rewrites_and_fails_loudly():
    from generate_models import apply_nullable_fixes

    source = (
        "class A(BaseModel):\n"
        "    a: Annotated[\n"
        "        B,\n"
        "        Field(description='x'),\n"
        "    ]\n"
        "    b: int = 3\n"
    )
    fixed, count = apply_nullable_fixes(source, [("A", "a"), ("A", "b")])
    assert count == 2
    assert "        B | None,\n" in fixed
    assert "    b: int | None = 3\n" in fixed
    assert apply_nullable_fixes(fixed, [("A", "a"), ("A", "b")]) == (fixed, 0)
    with pytest.raises(RuntimeError, match="A.missing"):
        apply_nullable_fixes(source, [("A", "missing")])

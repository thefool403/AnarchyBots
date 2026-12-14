"""Contract manifests + synthetic fixtures: structure, consistency, cross-checks.

Two independent transcriptions of the upstream docs exist: the JSON manifests/fixtures
(``contracts/``, ``tests/fixtures/``) and the SDK's Python tables (``AnarchyBots.constants`` /
``exceptions`` / ``rate_limits.rules``). The ``TestCrossCheck*`` classes compare them. A cross-check
is **skipped only while the target module does not exist yet**; once it exists a missing or
mismatching name is a failure.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import json
import re
import warnings
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.contract

ROOT = Path(__file__).resolve().parents[2]
CONTRACTS = ROOT / "contracts"
FIX = ROOT / "tests" / "fixtures"

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
EXPECTED_ENDPOINTS = {
    ("GET", "/me"),
    ("PATCH", "/me"),
    ("PUT", "/me/icon"),
    ("PUT", "/me/cover"),
    ("POST", "/me/gallery"),
    ("POST", "/media"),
    ("GET", "/threads/:threadId"),
    ("GET", "/events"),
    ("POST", "/events/test"),
    ("GET", "/webhook/failures"),
    ("POST", "/threads/:threadId/messages"),
    ("GET", "/threads/:threadId/messages/:messageId"),
    ("PATCH", "/threads/:threadId/messages/:messageId"),
    ("DELETE", "/threads/:threadId/messages/:messageId"),
    ("GET", "/live-rooms"),
    ("POST", "/live-rooms/:threadId/join"),
    ("POST", "/live-rooms/:threadId/leave"),
}
EXPECTED_EVENT_TYPES = [
    "message",
    "message.edited",
    "message.deleted",
    "interaction",
    "room.join",
    "room.leave",
    "room.speaker",
    "room.ready",
    "room.kicked",
    "room.end",
    "thread.added",
    "thread.removed",
    "ping",
]
EXPECTED_RULES = {
    "bot-api-ip",
    "bot-read",
    "bot-events",
    "bot-send",
    "bot-thread",
    "bot-edit",
    "bot-test",
    "bot-profile",
    "bot-icon",
    "bot-media",
    "bot-live",
}


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def fixture(rel: str) -> Any:
    return _load(FIX / rel)


@pytest.fixture(scope="module")
def api() -> dict[str, Any]:
    return _load(CONTRACTS / "api-v1.json")


@pytest.fixture(scope="module")
def errors() -> dict[str, Any]:
    return _load(CONTRACTS / "errors-v1.json")


@pytest.fixture(scope="module")
def events() -> dict[str, Any]:
    return _load(CONTRACTS / "events-v1.json")


@pytest.fixture(scope="module")
def rates() -> dict[str, Any]:
    return _load(CONTRACTS / "rate-limits-v1.json")


@pytest.fixture(scope="module")
def index() -> dict[str, Any]:
    return _load(FIX / "index.json")


def _template_regex(path: str) -> re.Pattern[str]:
    return re.compile(
        "^" + re.sub(r":[A-Za-z]+", r"[^/]+", re.escape(path).replace(r"\:", ":")) + "$"
    )


def _match_endpoint(api: dict[str, Any], method: str, path: str) -> dict[str, Any] | None:
    for e in api["endpoints"]:
        if e["method"] == method and _template_regex(e["path"]).match(path):
            return e
    return None


# ------------------------------------------------------------------------------- manifests
class TestManifestStructure:
    @pytest.mark.parametrize("name", ["api", "errors", "events", "rate-limits"])
    def test_common_metadata(self, name: str) -> None:
        m = _load(CONTRACTS / f"{name}-v1.json")
        assert m["contract"] == name
        assert m["version"] == "v1"
        assert m["api_prefix"] == "/bot-api/v1"
        assert m["retrieved"] == "2026-12-01"
        assert m["changelog_latest"] == "2026-11-29"
        assert m["unofficial"] is True
        assert "https://api.anarchyapps.org/developers/bots" in m["source_urls"]
        assert "https://api.anarchyapps.org/developers/bots#comunidad" in m["source_urls"]

    def test_manifests_are_lf_and_end_with_newline(self) -> None:
        for p in CONTRACTS.glob("*-v1.json"):
            raw = p.read_bytes()
            assert b"\r" not in raw, p
            assert raw.endswith(b"\n"), p

    def test_endpoint_inventory_is_exactly_the_documented_set(self, api: dict[str, Any]) -> None:
        assert {(e["method"], e["path"]) for e in api["endpoints"]} == EXPECTED_ENDPOINTS
        assert len(api["endpoints"]) == 17
        ids = [e["id"] for e in api["endpoints"]]
        assert len(ids) == len(set(ids))

    def test_endpoint_shape(
        self, api: dict[str, Any], errors: dict[str, Any], rates: dict[str, Any]
    ) -> None:
        causes = {r["cause"] for r in errors["errors"]}
        rules = {r["name"] for r in rates["rules"]}
        for e in api["endpoints"]:
            assert e["full_path"] == "/bot-api/v1" + e["path"]
            assert e["endpoint"] == f"{e['method']} {e['path']}"
            assert set(e["who"]) <= {"developer", "community"}
            assert e["who"]
            assert e["rate_rules"], e["id"]
            assert set(e["rate_rules"]) <= rules, e["id"]
            assert set(e["errors"]) <= causes, e["id"]
            assert {"invalid_token", "rate_limited"} <= set(e["errors"]), e["id"]
            assert e["request"]["kind"] in {"none", "json", "raw"}
            assert e["retry_safety_hint"] in {"read", "idempotent", "keyed", "unsafe"}
            assert [p["name"] for p in e["path_params"]] == re.findall(r":([A-Za-z]+)", e["path"])
            assert e["source"].startswith("https://api.anarchyapps.org/developers/bots#ref-")
            assert e["fixtures"], e["id"]

    def test_live_endpoints_are_community_only(self, api: dict[str, Any]) -> None:
        for e in api["endpoints"]:
            if "/live-rooms" in e["path"]:
                assert e["who"] == ["community"]
            else:
                assert e["who"] == ["developer", "community"]

    def test_raw_upload_endpoints(self, api: dict[str, Any]) -> None:
        raw = {e["id"] for e in api["endpoints"] if e["request"]["kind"] == "raw"}
        assert raw == {"putMeIcon", "putMeCover", "postMeGallery", "postMedia"}

    def test_idempotency_only_on_send(self, api: dict[str, Any]) -> None:
        keyed = [e["id"] for e in api["endpoints"] if e["retry_safety_hint"] == "keyed"]
        assert keyed == ["postMessage"]
        send = next(e for e in api["endpoints"] if e["id"] == "postMessage")
        assert send["request_headers"][0]["name"] == "Idempotency-Key"

    def test_limits_table(self, api: dict[str, Any]) -> None:
        limits = api["limits"]
        assert len(limits) == 47  # every row of the upstream Limits table
        by_const = {x["sdk_constant"]: x["value"] for x in limits if x["sdk_constant"]}
        assert by_const["MESSAGE_MAX_CHARS"] == 2000
        assert by_const["IMAGE_MAX_BYTES"] == 512 * 1024
        assert by_const["SIGNATURE_TOLERANCE_S"] == 300
        assert by_const["IDEMPOTENCY_KEY_TTL_S"] == 600
        assert by_const["EDIT_WINDOW_S"] == 900
        assert by_const["KICK_COOLDOWN_S"] == 1800

    def test_error_manifest(self, errors: dict[str, Any], api: dict[str, Any]) -> None:
        rows = errors["errors"]
        assert len(rows) == 33
        causes = [r["cause"] for r in rows]
        assert len(causes) == len(set(causes))
        assert all(c == c.lower() for c in causes)
        assert errors["anarchy_status_shared_by_causes"] == {
            "3216": ["room_not_found", "room_kicked", "too_many_rooms"]
        }
        ids = {e["id"] for e in api["endpoints"]}
        for r in rows:
            assert set(r["documented_on"]) <= ids
            assert r["http_status"] in {400, 401, 403, 404, 409, 413, 429, 500, 503}
            # every cause except the two global ones is listed on at least one route
            assert r["documented_on"] or r["cause"] in {"not_found", "internal"}
        by = {r["cause"]: r for r in rows}
        assert by["rate_limited"]["http_status"] == 429
        assert by["rate_limited"]["anarchy_status"] == 2105
        assert by["message_too_long"]["anarchy_status"] == 4402

    def test_rate_limit_manifest(self, rates: dict[str, Any], api: dict[str, Any]) -> None:
        names = {r["name"] for r in rates["rules"]}
        assert names == EXPECTED_RULES
        by = {r["name"]: r for r in rates["rules"]}
        for r in rates["rules"]:
            assert r["burst"] > 0
            assert r["refill_interval_seconds"] > 0
            assert r["window_cap"] > 0
            assert r["window_seconds"] > 0
            assert r["scope"] in {"ip", "bot", "bot_thread"}
        assert by["bot-thread"]["scope"] == "bot_thread"
        assert by["bot-api-ip"]["scope"] == "ip"
        # rule -> routes is the exact inverse of endpoint -> rules (IP rule applies to all)
        inverse: dict[str, set[str]] = {}
        for e in api["endpoints"]:
            for rule in e["rate_rules"]:
                inverse.setdefault(rule, set()).add(e["endpoint"])
        for r in rates["rules"]:
            if r["name"] != "bot-api-ip":
                assert set(r["routes"]) == inverse[r["name"]], r["name"]
        assert rates["over_limit"]["anarchy_statuscode"] == 2105

    def test_event_manifest(self, events: dict[str, Any]) -> None:
        assert events["event_types"] == EXPECTED_EVENT_TYPES
        assert [t["type"] for t in events["types"]] == EXPECTED_EVENT_TYPES
        for t in events["types"]:
            assert t["community_only"] == t["type"].startswith("room.")
            assert t["chat_scoped"] == (t["type"] != "ping")
            assert t["source"].endswith(f"#ev-{t['type']}")
        sig = events["delivery"]["webhook"]["signature"]
        assert sig["algorithm"] == "HMAC-SHA256"
        assert sig["format"] == "v1=<hex>"
        assert sig["tolerance_seconds"] == 300


# ------------------------------------------------------------------------------- fixtures
class TestFixtureHygiene:
    def test_all_text_fixtures_are_lf_utf8_json(self) -> None:
        for p in FIX.rglob("*.json"):
            raw = p.read_bytes()
            assert b"\r" not in raw, p
            assert raw.endswith(b"\n"), p
            json.loads(raw.decode("utf-8"))

    def test_no_real_looking_tokens(self) -> None:
        pattern = re.compile(rb"anb_[A-Za-z0-9_]{12,}")
        for base in (FIX, CONTRACTS):
            for p in base.rglob("*"):
                if p.is_file() and p.suffix in {".json", ".md", ".body", ".py"}:
                    for m in pattern.findall(p.read_bytes()):
                        assert m.startswith(b"anb_test_"), (p, m)

    def test_index_references_exist_and_nothing_is_orphaned(self, index: dict[str, Any]) -> None:
        referenced: set[str] = set()
        for op in index["operations"].values():
            referenced.update(op["responses"])
            referenced.update(op["documented_errors"].values())
        referenced.update(index["errors"].values())
        referenced.update(index["error_http_cases"].values())
        referenced.update(index["events"].values())
        referenced.update(index["event_extras"].values())
        referenced.update(index["webhook"]["vectors"])
        for rel in referenced:
            assert (FIX / rel).is_file(), rel
        on_disk = {
            p.relative_to(FIX).as_posix()
            for sub in ("responses", "errors", "events", "webhook")
            for p in (FIX / sub).rglob("*.json")
        }
        assert on_disk == referenced

    def test_every_endpoint_has_fixtures_and_manifest_matches_index(
        self, api: dict[str, Any], index: dict[str, Any]
    ) -> None:
        for e in api["endpoints"]:
            assert sorted(e["fixtures"]) == sorted(index["operations"][e["id"]]["responses"]), e[
                "id"
            ]
            for rel in e["fixtures"]:
                assert (FIX / rel).is_file(), rel


class TestResponseFixtures:
    def _all(self) -> list[Path]:
        return sorted((FIX / "responses").glob("*.json"))

    def test_requests_match_documented_endpoints(self, api: dict[str, Any]) -> None:
        assert self._all()
        for p in self._all():
            fx = _load(p)
            req = fx["request"]
            e = _match_endpoint(api, req["method"], req["path"])
            assert e is not None, p.name
            assert e["id"] == fx["operation"] == p.name.split("__")[0].removesuffix(".json"), p.name
            assert req["full_path"] == "/bot-api/v1" + req["path"]
            assert req["headers"]["Authorization"].startswith("Bot anb_test_")
            assert fx["synthetic"] is True

    def test_raw_uploads_reference_existing_images(self, api: dict[str, Any]) -> None:
        for p in self._all():
            req = _load(p)["request"]
            if "body_file" in req:
                assert req["body"] is None
                assert (FIX / req["body_file"]).is_file()
                assert req["headers"]["Content-Type"].startswith("image/")

    def test_responses_carry_documented_fields(self, api: dict[str, Any]) -> None:
        for p in self._all():
            fx = _load(p)
            e = _match_endpoint(api, fx["request"]["method"], fx["request"]["path"])
            assert e is not None
            resp = fx["response"]
            assert resp["status"] == 200
            body = resp["body"]
            bare = p.stem.endswith("__bare")
            if bare:
                assert not any(k.startswith("anarchy:") for k in body)
            else:
                assert body["anarchy:statuscode"] == 0
                assert isinstance(body["anarchy:timestamp"], str)
                assert isinstance(body["anarchy:duration"], str)
            for field in e["response"]["fields"]:
                if field["required"]:
                    assert field["name"] in body, (p.name, field["name"])

    def test_idempotent_replay_header(self) -> None:
        fx = fixture("responses/postMessage__idempotent_replay.json")
        assert fx["response"]["headers"]["Idempotent-Replayed"] == "true"
        assert fx["request"]["headers"]["Idempotency-Key"] == "pedido-42"
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", fx["request"]["headers"]["Idempotency-Key"])

    def test_every_send_fixture_has_a_valid_idempotency_key(self) -> None:
        for p in (FIX / "responses").glob("postMessage*.json"):
            key = _load(p)["request"]["headers"].get("Idempotency-Key")
            assert key, p.name
            assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key), p.name

    def test_patch_me_null_vs_omitted(self) -> None:
        assert fixture("responses/patchMe__read_profile.json")["request"]["body"] == {}
        cleared = fixture("responses/patchMe__clear_fields.json")["request"]["body"]
        assert cleared
        assert all(v is None for v in cleared.values())

    def test_embed_wire_shapes(self) -> None:
        fx = fixture("responses/postMessage__embed.json")
        req_embed = fx["request"]["body"]["embed"]
        stored = fx["response"]["body"]["message"]["extensions"]["bot"]["embed"]
        assert isinstance(req_embed["image"], str)
        assert stored["image"] == {
            "url": req_embed["image"]
        }  # string on the way in, {url} when stored
        assert fx["response"]["body"]["message"]["extensions"]["bot"]["text"] == "Resultado:"

    def test_ids_stay_strings(self) -> None:
        fx = fixture("responses/postMessage.json")["response"]["body"]["message"]
        assert isinstance(fx["messageId"], str)
        assert isinstance(fx["threadId"], str)
        me = fixture("responses/getMe__community.json")["response"]["body"]
        assert all(isinstance(t, str) for t in me["threadIds"])
        assert isinstance(me["threadList"][0]["ndcId"], int)


class TestErrorFixtures:
    def test_one_fixture_per_documented_cause(
        self, errors: dict[str, Any], index: dict[str, Any]
    ) -> None:
        causes = {r["cause"] for r in errors["errors"]}
        assert set(index["errors"]) == causes
        assert {p.stem for p in (FIX / "errors").glob("*.json")} == causes

    def test_status_codes_and_messages_match_manifest(self, errors: dict[str, Any]) -> None:
        for row in errors["errors"]:
            fx = fixture(f"errors/{row['cause']}.json")
            resp = fx["response"]
            body = resp["body"]
            assert resp["status"] == row["http_status"], row["cause"]
            assert body["anarchy:statuscode"] == row["anarchy_status"], row["cause"]
            assert body["anarchy:error"] == row["cause"]
            assert body["anarchy:message"] == row["message"]
            assert ("anarchy:field" in body) == row["carries_field"], row["cause"]

    def test_retry_headers(self) -> None:
        h = fixture("errors/rate_limited.json")["response"]["headers"]
        assert h["Retry-After"].isdigit()
        assert h["X-RateLimit-Rule"].startswith("bot-")
        assert fixture("errors/unavailable.json")["response"]["headers"]["Retry-After"].isdigit()

    def test_request_paths_resolve_to_endpoints(
        self, api: dict[str, Any], errors: dict[str, Any]
    ) -> None:
        for row in errors["errors"]:
            if row["cause"] == "not_found":
                continue
            req = fixture(f"errors/{row['cause']}.json")["request"]
            e = _match_endpoint(api, req["method"], req["path"])
            assert e is not None, row["cause"]
            if row["documented_on"]:
                assert e["id"] in row["documented_on"], (row["cause"], e["id"])

    def test_http_edge_cases(self, index: dict[str, Any]) -> None:
        assert len(index["error_http_cases"]) >= 20
        for name, rel in index["error_http_cases"].items():
            fx = fixture(rel)
            assert fx["case"] == name
            resp = fx["response"]
            if "body_file" in resp:
                assert (FIX / resp["body_file"]).is_file()
            else:
                assert "body" in resp
        assert fixture("errors/_http/api_error_in_200.json")["response"]["status"] == 200
        assert fixture("errors/_http/redirect_302.json")["response"]["status"] == 302
        raw = (FIX / "errors/_http/invalid_utf8_200.body").read_bytes()
        with pytest.raises(UnicodeDecodeError):
            raw.decode("utf-8")
        with pytest.raises(ValueError):
            json.loads((FIX / "errors/_http/malformed_json_200.body").read_bytes())
        assert json.loads((FIX / "errors/_http/json_array_200.body").read_bytes()) == []


class TestEventFixtures:
    def test_every_documented_type_has_a_fixture(
        self, events: dict[str, Any], index: dict[str, Any]
    ) -> None:
        assert list(index["events"]) == events["event_types"]
        for t in events["types"]:
            ev = fixture(t["fixture"])
            assert ev["type"] == t["type"]
            assert UUID_RE.match(ev["eventId"])
            assert UUID_RE.match(ev["botId"])
            assert ev["eventTime"].endswith("Z")
            for field in events["common_fields"]:
                if field["name"] in {"threadId", "ndcId"} and not t["chat_scoped"]:
                    assert field["name"] not in ev
                else:
                    assert field["name"] in ev, (t["type"], field["name"])
            for field in t["extra_fields"]:
                if field["required"]:
                    assert field["name"] in ev, (t["type"], field["name"])
            if t["chat_scoped"]:
                assert isinstance(ev["threadId"], str)
                assert ev["threadId"].isdigit()
                assert isinstance(ev["ndcId"], int)

    def test_event_ids_are_unique(self, index: dict[str, Any]) -> None:
        ids = [
            fixture(rel)["eventId"]
            for rel in [*index["events"].values(), *index["event_extras"].values()]
        ]
        assert len(ids) == len(set(ids))

    def test_extras(self) -> None:
        unknown = fixture("events/unknown_future_type.json")
        assert unknown["type"] not in EXPECTED_EVENT_TYPES
        assert UUID_RE.match(unknown["eventId"])
        extra = fixture("events/message_extra_fields.json")
        assert "futureTopLevelField" in extra
        assert "futureMessageField" in extra["message"]
        assert fixture("events/message_read_all.json")["trigger"] is None
        assert "command" not in fixture("events/message_mention.json")
        assert fixture("events/message_reply.json")["message"]["replyMessageId"] == "90200"
        assert fixture("events/interaction_null_nickname.json")["user"]["nickname"] is None

    def test_event_page_fixture_mixes_known_and_unknown(self) -> None:
        page = fixture("responses/getEvents.json")["response"]["body"]
        types = [e["type"] for e in page["eventList"]]
        assert "message" in types
        assert "poll.vote" in types
        assert isinstance(page["cursor"], str)


def reference_verify(
    raw_body: bytes,
    headers: dict[str, str],
    secrets: list[str],
    now: int,
    expect_bot_id: str | None,
) -> tuple[bool, bool]:
    """Port of the official echo_bot.py ``verify`` (+ multi-secret + bot match).

    Returns ``(signature_ok, accepted)``.
    """
    ts = headers.get("X-Anarchy-Bot-Timestamp", "")
    sig = headers.get("X-Anarchy-Bot-Signature", "")
    if not ts.isdigit() or abs(now - int(ts)) > 300 or not sig.startswith("v1="):
        return False, False
    got = sig[3:]
    sig_ok = False
    for secret in secrets:
        expected = hmac.new(
            secret.encode(), ts.encode() + b"." + raw_body, hashlib.sha256
        ).hexdigest()
        if len(got) == len(expected) and hmac.compare_digest(got, expected):
            sig_ok = True
            break
    if not sig_ok:
        return False, False
    try:
        event = json.loads(raw_body)
    except ValueError:
        return True, False
    if expect_bot_id is not None and event.get("botId") != expect_bot_id:
        return True, False
    return True, True


class TestWebhookVectors:
    def test_vectors_agree_with_the_reference_algorithm(self, index: dict[str, Any]) -> None:
        names = set()
        for rel in index["webhook"]["vectors"]:
            v = fixture(rel)
            body = (FIX / v["body_file"]).read_bytes()
            sig_ok, accepted = reference_verify(
                body, v["headers"], v["verify_secrets"], v["reference_now"], v.get("expect_bot_id")
            )
            exp = v["expected"]
            assert accepted == exp["valid"], v["name"]
            assert sig_ok == exp["signature_valid"], v["name"]
            assert exp["event_id"] == (json.loads(body)["eventId"] if exp["valid"] else None), v[
                "name"
            ]
            names.add(v["name"])
        assert {
            "valid",
            "stale_301",
            "future_301",
            "signature_too_short",
            "tampered_body",
            "rotation_old_secret_accepted_during_rotation",
        } <= names
        assert len(names) >= 30

    def test_vector_shapes(self, index: dict[str, Any]) -> None:
        assert (
            index["webhook"]["reference_now"]
            == fixture(index["webhook"]["vectors"][0])["reference_now"]
        )
        for rel in index["webhook"]["vectors"]:
            v = fixture(rel)
            assert v["synthetic"] is True
            assert (FIX / v["body_file"]).is_file()
            assert v["verify_secrets"]

    def test_bodies_are_byte_exact_and_not_reserialised(self) -> None:
        pretty = (FIX / "webhook/event_message_pretty.body").read_bytes()
        compact = (FIX / "webhook/event_message.body").read_bytes()
        assert pretty != compact
        assert json.loads(pretty) == json.loads(compact)
        assert b"\r" not in pretty
        uni = (FIX / "webhook/event_interaction_unicode.body").read_bytes()
        assert "Sí".encode() in uni  # raw UTF-8, not \u escapes

    def test_duplicate_delivery_shares_event_id(self) -> None:
        a = fixture("webhook/valid.json")
        b = fixture("webhook/valid_retry_attempt_2.json")
        assert a["body_file"] == b["body_file"]
        assert a["headers"]["X-Anarchy-Bot-Timestamp"] != b["headers"]["X-Anarchy-Bot-Timestamp"]
        assert b["headers"]["X-Anarchy-Bot-Attempt"] == "2"


MAGIC = {
    "PNG": lambda b: b.startswith(b"\x89PNG\r\n\x1a\n"),
    "JPEG": lambda b: b.startswith(b"\xff\xd8\xff"),
    "GIF": lambda b: b[:6] in {b"GIF87a", b"GIF89a"},
    "WEBP": lambda b: len(b) >= 12 and b[:4] == b"RIFF" and b[8:12] == b"WEBP",
}
DECODABLE_DESPITE_BEING_MALFORMED = {"png_with_trailing_html.png"}


class TestImageFixtures:
    def test_valid_images_have_correct_magic_and_size(self, index: dict[str, Any]) -> None:
        for name, meta in index["images"]["valid"].items():
            data = (FIX / "images" / name).read_bytes()
            assert MAGIC[meta["format"]](data), name
            assert len(data) == meta["bytes"] == len(data) <= 512 * 1024
            assert hashlib.sha256(data).hexdigest() == meta["sha256"]

    def test_valid_images_decode_with_pillow(self, index: dict[str, Any]) -> None:
        pil = pytest.importorskip("PIL.Image")
        for name, meta in index["images"]["valid"].items():
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                with pil.open(BytesIO((FIX / "images" / name).read_bytes())) as im:
                    im.load()
                    assert im.format == meta["format"], name
                    assert im.size == (meta["width"], meta["height"]), name

    def test_malformed_images_do_not_pass_magic_plus_full_decode(
        self, index: dict[str, Any]
    ) -> None:
        pil = pytest.importorskip("PIL.Image")
        for name in index["images"]["malformed"]:
            data = (FIX / "images" / "malformed" / name).read_bytes()
            magic_ok = any(check(data) for check in MAGIC.values())
            decodes = False
            if magic_ok:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    try:
                        with pil.open(BytesIO(data)) as im:
                            im.load()
                        decodes = True
                    except Exception:
                        decodes = False
            if name in DECODABLE_DESPITE_BEING_MALFORMED:
                assert magic_ok, name
                assert decodes, name
            else:
                assert not (magic_ok and decodes), name

    def test_bmp_is_a_real_but_unsupported_image(self) -> None:
        pil = pytest.importorskip("PIL.Image")
        data = (FIX / "images/malformed/unsupported_bmp.bmp").read_bytes()
        with pil.open(BytesIO(data)) as im:
            assert im.format == "BMP"
        assert not any(check(data) for check in MAGIC.values())


# ------------------------------------------------------------------------------- cross-checks
def _need(module: str) -> Any:
    """Import ``module`` or skip while it does not exist yet (a broken one still fails)."""
    try:
        return importlib.import_module(module)
    except ModuleNotFoundError as exc:
        missing = exc.name or ""
        if module == missing or module.startswith(missing + "."):
            pytest.skip(f"{module} not available yet ({exc})")
        raise


def _require(obj: Any, name: str, module: str) -> Any:
    assert hasattr(obj, name), f"{module} must define `{name}` (frozen in docs/architecture.md)"
    return getattr(obj, name)


class TestCrossCheckConstants:
    def test_limits(self, api: dict[str, Any]) -> None:
        mod = _need("AnarchyBots.constants")
        limits = _require(mod, "Limits", "AnarchyBots.constants")
        problems = []
        for lim in api["limits"]:
            const = lim["sdk_constant"]
            if const is None:
                continue
            if not hasattr(limits, const):
                problems.append(f"missing Limits.{const}")
            elif getattr(limits, const) != lim["value"]:
                problems.append(
                    f"Limits.{const}={getattr(limits, const)!r} != manifest {lim['value']!r} "
                    f"({lim['doc_label']})"
                )
        assert not problems, problems

    def test_event_types(self, events: dict[str, Any]) -> None:
        mod = _need("AnarchyBots.constants")
        assert set(_require(mod, "EVENT_TYPES", "AnarchyBots.constants")) == set(
            events["event_types"]
        )
        assert len(_require(mod, "EVENT_TYPES", "AnarchyBots.constants")) == 13

    def test_api_prefix_and_base_url(self, api: dict[str, Any]) -> None:
        mod = _need("AnarchyBots.constants")
        assert _require(mod, "API_PREFIX", "AnarchyBots.constants") == api["api_prefix"]
        assert (
            _require(mod, "DEFAULT_BASE_URL", "AnarchyBots.constants")
            + _require(mod, "API_PREFIX", "AnarchyBots.constants")
            == api["base_url"]
        )

    def test_staff_roles_and_prefix_symbols(self) -> None:
        mod = _need("AnarchyBots.constants")
        assert (mod.ROLE_AGENT, mod.ROLE_LEADER, mod.ROLE_CURATOR) == (100, 101, 102)
        assert set(mod.STAFF_ROLES) == {100, 101, 102}
        assert set(mod.ALLOWED_PREFIX_SYMBOLS) == set("!$%&*+-=~>;")

    def test_error_table_if_provided(self, errors: dict[str, Any]) -> None:
        mod = _need("AnarchyBots.constants")
        if not hasattr(mod, "ERROR_TABLE"):
            pytest.skip(
                "constants.ERROR_TABLE is not part of the frozen interface and is not provided"
            )
        table = mod.ERROR_TABLE
        assert set(table) == {r["cause"] for r in errors["errors"]}
        for row in errors["errors"]:
            entry = table[row["cause"]]
            if isinstance(entry, dict):
                http, code = (
                    entry.get("http_status", entry.get("http")),
                    entry.get("anarchy_status", entry.get("code")),
                )
            elif hasattr(entry, "http_status"):
                http, code = entry.http_status, entry.anarchy_status
            else:
                http, code = entry[0], entry[1]
            assert (http, code) == (row["http_status"], row["anarchy_status"]), row["cause"]


class TestCrossCheckExceptions:
    def test_error_classes_cover_exactly_the_documented_causes(
        self, errors: dict[str, Any]
    ) -> None:
        mod = _need("AnarchyBots.exceptions")
        classes = _require(mod, "ERROR_CLASSES", "AnarchyBots.exceptions")
        causes = {r["cause"] for r in errors["errors"]}
        assert set(classes) == causes
        assert set(_require(mod, "KNOWN_ERROR_CAUSES", "AnarchyBots.exceptions")) == causes
        assert len({classes[c] for c in causes}) == len(causes), (
            "every cause needs its own subclass"
        )
        for cause in causes:
            assert issubclass(classes[cause], mod.APIError)

    def test_error_from_response_maps_every_fixture(
        self, errors: dict[str, Any], api: dict[str, Any]
    ) -> None:
        mod = _need("AnarchyBots.exceptions")
        classes = _require(mod, "ERROR_CLASSES", "AnarchyBots.exceptions")
        factory = _require(mod, "error_from_response", "AnarchyBots.exceptions")
        for row in errors["errors"]:
            fx = fixture(f"errors/{row['cause']}.json")
            resp, req = fx["response"], fx["request"]
            exc = factory(
                http_status=resp["status"],
                body=resp["body"],
                headers=resp["headers"],
                method=req["method"],
                endpoint=f"{req['method']} {req['path']}",
                bot_id=None,
                attempt=1,
                request_id=None,
            )
            assert type(exc) is classes[row["cause"]], row["cause"]
            assert exc.cause == row["cause"]
            assert exc.http_status == row["http_status"]
            assert exc.anarchy_status == row["anarchy_status"]
            assert exc.safe_message == row["message"]
            if row["carries_field"]:
                assert exc.field == "body.buttons.0.label"
        rl = fixture("errors/rate_limited.json")["response"]
        exc = factory(
            http_status=429,
            body=rl["body"],
            headers=rl["headers"],
            method="POST",
            endpoint="POST /threads/:threadId/messages",
        )
        assert exc.retry_after == 2
        assert exc.rule == "bot-send"

    def test_shared_anarchy_status_maps_to_different_classes(self) -> None:
        mod = _need("AnarchyBots.exceptions")
        c = mod.ERROR_CLASSES
        assert len({c["room_not_found"], c["room_kicked"], c["too_many_rooms"]}) == 3

    def test_unknown_cause_falls_back_to_unknown_api_error(self) -> None:
        mod = _need("AnarchyBots.exceptions")
        factory = _require(mod, "error_from_response", "AnarchyBots.exceptions")
        for name in ("unknown_cause__4xx", "unknown_cause__5xx"):
            fx = fixture(f"errors/_http/{name}.json")
            resp = fx["response"]
            exc = factory(
                http_status=resp["status"],
                body=resp["body"],
                headers=resp["headers"],
                method="GET",
                endpoint="GET /me",
            )
            assert isinstance(exc, mod.UnknownAPIError)
            assert exc.cause == resp["body"]["anarchy:error"]
            assert exc.http_status == resp["status"]

    def test_server_message_echoing_the_token_is_redacted(self) -> None:
        mod = _need("AnarchyBots.exceptions")
        factory = _require(mod, "error_from_response", "AnarchyBots.exceptions")
        fx = fixture("errors/_http/error_message_echoes_token.json")
        resp = fx["response"]
        exc = factory(
            http_status=resp["status"],
            body=resp["body"],
            headers=resp["headers"],
            method="GET",
            endpoint="GET /me",
        )
        for text in (str(exc), repr(exc), str(getattr(exc, "safe_message", ""))):
            assert "anb_test_0123456789abcdef" not in text


class TestCrossCheckRateLimits:
    def test_default_rules_match_manifest(self, rates: dict[str, Any]) -> None:
        mod = _need("AnarchyBots.rate_limits.rules")
        rules = _require(mod, "DEFAULT_RULES", "AnarchyBots.rate_limits.rules")
        assert set(rules) == EXPECTED_RULES
        problems = []
        for r in rates["rules"]:
            got = rules[r["name"]]
            for attr, want in (
                ("burst", r["burst"]),
                ("refill_interval", r["refill_interval_seconds"]),
                ("window_cap", r["window_cap"]),
                ("window_seconds", r["window_seconds"]),
            ):
                value = getattr(got, attr, None)
                if value is None or abs(float(value) - float(want)) > 1e-9:
                    problems.append(f"{r['name']}.{attr}: sdk={value!r} manifest={want!r}")
        assert not problems, problems

    def test_rule_registry_routes_match_manifest(self, rates: dict[str, Any]) -> None:
        mod = _need("AnarchyBots.rate_limits.rules")
        registry_cls = _require(mod, "RuleRegistry", "AnarchyBots.rate_limits.rules")
        try:
            registry = registry_cls()
        except TypeError:
            pytest.skip(
                "RuleRegistry() needs constructor arguments; cannot instantiate generically"
            )
        for endpoint, names in rates["endpoint_rules"].items():
            got = {n for n in registry.rules_for(endpoint) if n != "bot-api-ip"}
            assert got == set(names), endpoint

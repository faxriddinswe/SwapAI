import json
import time
from typing import Any

import pytest

from swapai.security.redact import (
    REPLACEMENT,
    Redactor,
    get_default_redactor,
    is_sensitive_name,
)

KEY = "sk-" + "a1B2c3D4e5F6g7H8i9J0k1L2"
GOOGLE = "AIza" + "x" * 35
GH = "ghp_" + "A" * 36
AWS = "AKIA" + "B" * 16


@pytest.fixture
def r() -> Redactor:
    return Redactor()


@pytest.mark.parametrize("secret", [KEY, GOOGLE, GH, AWS])
def test_provider_shapes(r: Redactor, secret: str) -> None:
    out = r.redact(f"token is {secret} ok")
    assert secret not in out
    assert REPLACEMENT in out


def test_exact_secret(r: Redactor) -> None:
    r.register_secret("my-super-secret-value")
    assert r.redact("x my-super-secret-value y") == f"x {REPLACEMENT} y"


def test_short_secret_ignored(r: Redactor) -> None:
    r.register_secret("abc")
    assert r.redact("abc def") == "abc def"


def test_longest_secret_first(r: Redactor) -> None:
    r.register_secret("secretvalue1")
    r.register_secret("secretvalue1-extended")
    r.register_secret("secretvalue1")  # duplicate is a no-op
    assert r.redact("secretvalue1-extended") == REPLACEMENT


def test_authorization_header(r: Redactor) -> None:
    out = r.redact("Authorization: Bearer abc123def456ghi\nnext line")
    assert "abc123" not in out
    assert "next line" in out
    assert "Authorization: Bearer " in out


def test_authorization_json_style(r: Redactor) -> None:
    out = r.redact('{"authorization": "Bearer tok_abcdefghij"}')
    assert "tok_abcdefghij" not in out


def test_bare_bearer(r: Redactor) -> None:
    assert "abcdefghijk" not in r.redact("curl with Bearer abcdefghijk now")


def test_api_key_headers(r: Redactor) -> None:
    for line in ("x-goog-api-key: zzzzzzzzzz", "X-Api-Key=zzzzzzzzzz", "api-key: zzzzzzzzzz"):
        assert "zzzzzzzzzz" not in r.redact(line)


def test_url_query_key(r: Redactor) -> None:
    out = r.redact("https://x.test/v1?alt=sse&key=SECRETVALUE99&b=2")
    assert "SECRETVALUE99" not in out
    assert "&b=2" in out
    assert "alt=sse" in out


def test_plain_text_untouched(r: Redactor) -> None:
    text = "def f(key): return key  # the sk- prefix is short: sk-abc"
    assert r.redact(text) == text


@pytest.mark.parametrize(
    "text",
    [
        f"Authorization: Bearer {KEY}",
        f"url?key={GOOGLE}&x=1",
        f"{GH} and {AWS}",
        "x-api-key: abcdefghijkl",
    ],
)
def test_idempotent(r: Redactor, text: str) -> None:
    once = r.redact(text)
    assert r.redact(once) == once


def test_redact_obj(r: Redactor) -> None:
    r.register_secret("exact-value-12345")
    obj: dict[str, Any] = {
        "a": ["exact-value-12345", 5, None, ("Bearer abcdefghij",)],
        "exact-value-12345": {"n": True},
    }
    out = r.redact_obj(obj)
    assert out == {
        "a": [REPLACEMENT, 5, None, ["Bearer " + REPLACEMENT]],
        REPLACEMENT: {"n": True},
    }
    assert obj["a"][0] == "exact-value-12345"  # input not mutated


def test_redact_obj_bytes_decoded(r: Redactor) -> None:
    assert r.redact_obj(b"raw") == "raw"


@pytest.mark.parametrize(
    "chunk",
    ["a" * 1000, "Bearer " + "a" * 5000, "key=" + "&" * 100, "sk-" + "a" * 1000 + " ", " \t" * 500],
)
def test_big_input_linear(r: Redactor, chunk: str) -> None:
    r.register_secret("another-secret-value")
    text = chunk * (1_000_000 // len(chunk))
    start = time.monotonic()
    r.redact(text)
    assert time.monotonic() - start < 10


def test_default_instance() -> None:
    assert get_default_redactor() is get_default_redactor()


@pytest.mark.parametrize(
    "text, leaked",
    [
        ("api_key: sk_live_abcdefghijkl", "sk_live_abcdefghijkl"),
        ("GEMINI_API_KEY=abcdefgh12345", "abcdefgh12345"),
        ("password=hunter2hunter2", "hunter2hunter2"),
        ('{"api_key": "zzzz"}', "zzzz"),
        ("X-Auth-Token: abcdefghijkl", "abcdefghijkl"),
        ("client-secret = 'abc def'", "abc def"),
        ("db_credentials=abcdefghij", "abcdefghij"),
        ("a:b:password=hunterhunter", "hunterhunter"),
        ("PASSWD=abcdefghij", "abcdefghij"),
    ],
)
def test_generic_name_value(r: Redactor, text: str, leaked: str) -> None:
    out = r.redact(text)
    assert leaked not in out
    assert r.redact(out) == out


def test_generic_keeps_benign(r: Redactor) -> None:
    for text in ("max_tokens: 100", "author: somebodylong"):
        assert r.redact(text) == text
    assert r.redact('{"input_tokens": 3}') == '{"input_tokens": 3}'


def test_redact_obj_sensitive_keys(r: Redactor) -> None:
    out = r.redact_obj({"API_KEY": "abc", "n": {"password": "p"}, "input_tokens": 3, "ok": "hi"})
    assert out == {
        "API_KEY": REPLACEMENT,
        "n": {"password": REPLACEMENT},
        "input_tokens": 3,
        "ok": "hi",
    }


def test_redact_obj_key_collision_keeps_values(r: Redactor) -> None:
    r.register_secret("collide-val-0001")
    r.register_secret("collide-val-0002")
    out = r.redact_obj({"collide-val-0001": "a", "collide-val-0002": "b"})
    assert isinstance(out, dict)
    assert sorted(out.values()) == ["a", "b"]
    assert len(out) == 2


def test_redact_obj_coerces_unknown_types(r: Redactor) -> None:
    r.register_secret("coerce-secret-xyz")
    out = r.redact_obj({"e": ValueError("coerce-secret-xyz"), "s": {"coerce-secret-xyz"}})
    assert "coerce-secret-xyz" not in json.dumps(out)


def test_registered_secret_encoded_forms(r: Redactor) -> None:
    secret = 'p@ss word/"quoted"&more'  # noqa: S105
    r.register_secret(secret)
    from urllib.parse import quote

    for form in (secret, quote(secret), quote(secret, safe=""), json.dumps(secret)[1:-1]):
        assert form not in r.redact(f"x {form} y")


def test_jwt_and_pem(r: Redactor) -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.abcdefghijk_lmn-op"
    assert jwt not in r.redact(f"t={jwt}")
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJB\n-----END RSA PRIVATE KEY-----"
    out = r.redact(f"before\n{pem}\nafter")
    assert "MIIB" not in out
    assert "before" in out
    assert "after" in out
    assert "MIIB" not in r.redact("-----BEGIN PRIVATE KEY-----\nMIIBxxxx truncated")


def test_gsk_unverified_shape(r: Redactor) -> None:
    assert "gsk_" + "a" * 30 not in r.redact("k gsk_" + "a" * 30)


@pytest.mark.parametrize(
    "chunk",
    [
        "=",
        '"',
        "a",
        " ",
        "a=",
        'key="',
        "key=a ",
        "password:",
        "-----BEGIN PRIVATE KEY-----",
        "eyJ",
        "Authorization: ",
        '"a":"',
        "x" * 63 + "=",
        "token" * 13 + "=",
    ],
)
def test_pathological_inputs_fast(r: Redactor, chunk: str) -> None:
    text = chunk * (1_000_000 // len(chunk))
    start = time.monotonic()
    r.redact(text)
    assert time.monotonic() - start < 2


@pytest.mark.parametrize(
    "name",
    ["api_key", "API_KEY", "GEMINI_API_KEY", "x-api-key", "access_token", "refresh_token",
     "id_token", "auth_token", "client_secret", "password", "db_password", "Authorization",
     "Cookie", "Set-Cookie", "key", "apiKey", "private_key", "passwd", "credentials"],
)  # fmt: skip
def test_sensitive_names(name: str) -> None:
    assert is_sensitive_name(name)


@pytest.mark.parametrize(
    "name",
    ["monkey", "turkey", "keyboard", "sort_key", "primary_key", "tokens", "input_tokens",
     "max_tokens", "token_count", "token_limit", "password_hint", "author", "secret_name",
     "user_id", "key_path", "auth_type"],
)  # fmt: skip
def test_benign_names(name: str) -> None:
    assert not is_sensitive_name(name)


@pytest.mark.parametrize(
    "text",
    ["monkey: bananabananas", "turkey=sandwich_long", "keyboard: qwertyuiop",
     "sort_key: created_at_desc", "primary_key=id_column_name", "tokens: 123456789012",
     "input_tokens=1234567890", "token_count=12345678", "password_hint=blue-tiger-9"],
)  # fmt: skip
def test_false_positives_untouched(r: Redactor, text: str) -> None:
    assert r.redact(text) == text


def test_short_values_for_clear_secret_names(r: Redactor) -> None:
    assert r.redact("password: abcd") == f"password: {REPLACEMENT}"
    assert r.redact("api_key=wxyz") == f"api_key={REPLACEMENT}"
    assert r.redact("password: abc") == "password: abc"  # < 4 chars
    assert r.redact("auth=abcd") == "auth=abcd"  # not a clear-secret name, short


def test_cookie_lines(r: Redactor) -> None:
    out = r.redact("Cookie: session=abc123; other=1\nnext")
    assert "abc123" not in out
    assert "other=1" not in out
    assert out.endswith("next")
    assert "xyz" not in r.redact("Set-Cookie: sid=xyz; HttpOnly")


def test_nested_after_benign_pair(r: Redactor) -> None:
    assert "hunterhunter" not in r.redact("monkey:a:password=hunterhunter")


def test_redact_obj_masks_non_str_under_sensitive_key(r: Redactor) -> None:
    out = r.redact_obj(
        {"password": 123456789, "x": {"auth": ["tok12345"]}, "k": {"password": b"zz"},
         "input_tokens": 5, "max_tokens": 9, "auth": None}
    )  # fmt: skip
    assert out == {
        "password": REPLACEMENT,
        "x": {"auth": REPLACEMENT},
        "k": {"password": REPLACEMENT},
        "input_tokens": 5,
        "max_tokens": 9,
        "auth": None,
    }

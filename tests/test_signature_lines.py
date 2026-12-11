"""signature.sign_off and signature.reply_lines: a custom last line on every
email, links under replies only, and the link budget that allows them."""

from types import SimpleNamespace as N

import pytest
from pydantic import ValidationError

from sellbird.config import SignatureConfig
from sellbird.email_style import sign_off_line, style_problems, with_reply_signature, with_sign_off
from sellbird.gate import MAX_LINKS, MAX_REPLY_LINKS, autopilot_review, pre_send_check

SITE = "https://acme.example"
PROFILE = "https://www.linkedin.com/company/acme-example/"


def cfg(sign_off="", reply_lines=(), name="Sam Rivera"):
    sig = SignatureConfig(sign_off=sign_off, reply_lines=list(reply_lines))
    return N(persona=N(name=name, email="sam@acme.example"),
             channels=N(email=N(signature=sig, link_domains=[], phone_numbers=[])))


def test_default_sign_off_is_first_name():
    assert sign_off_line(cfg()) == "Sam"
    assert with_sign_off("Hi Jo,\n\nWorth a look?\n\nBest,\nSam", "Sam Rivera") \
        == "Hi Jo,\n\nWorth a look?\n\nSam"


def test_custom_sign_off_replaces_name_and_model_sign_offs():
    c = cfg(sign_off="Sam, Acme Ltd")
    assert sign_off_line(c) == "Sam, Acme Ltd"
    for ending in ("Best,\nSam", "Sam", "Sam, Acme Ltd", "Thanks,\nSam Rivera"):
        assert with_sign_off(f"Hi Jo,\n\nWorth a look?\n\n{ending}", "Sam Rivera",
                             line="Sam, Acme Ltd") == "Hi Jo,\n\nWorth a look?\n\nSam, Acme Ltd"


def test_custom_sign_off_passes_cold_style_rules():
    body = with_sign_off("Hi Jo,\n\nYour site sends bookings to a phone line after hours.\n\n"
                         "Want a mockup with online booking?", "Sam", line="Sam, Acme Ltd")
    assert style_problems("Bookings after hours", body, kind="cold", step=1) == []


@pytest.mark.parametrize("bad", ["Sam https://acme.example", "Sam, www.acme.example",
                                 "Sam sam@acme.example", "Sam, acme.com"])
def test_sign_off_refuses_links(bad):
    with pytest.raises(ValidationError):
        SignatureConfig(sign_off=bad)


def test_reply_lines_cleaned():
    assert SignatureConfig(reply_lines=["  https://acme.example ", "", None]).reply_lines \
        == ["https://acme.example"]
    assert SignatureConfig(reply_lines="https://acme.example").reply_lines == ["https://acme.example"]


def test_reply_signature_added_once():
    c = cfg(sign_off="Sam, Acme Ltd", reply_lines=[SITE, PROFILE])
    out = with_reply_signature("Thursday works.\n\nBest,\nSam", c)
    assert out == f"Thursday works.\n\nSam, Acme Ltd\n{SITE}\n{PROFILE}"
    assert with_reply_signature(out, c) == out


def test_reply_unchanged_without_signature_settings():
    assert with_reply_signature("Thursday works.\n\nCheers, Sam", cfg()) == "Thursday works.\n\nCheers, Sam"


def test_reply_may_carry_two_links_cold_only_one():
    assert (MAX_LINKS, MAX_REPLY_LINKS) == (1, 2)
    body = with_reply_signature("Thursday works.", cfg(sign_off="Sam, Acme Ltd",
                                                       reply_lines=[SITE, PROFILE]))
    assert pre_send_check("jo@example.org", "Re: hi", body, kind="reply")
    cold = pre_send_check("jo@example.org", "Hi", body, kind="sequence")
    assert any("too many links (2 > 1)" in r for r in cold.reasons)
    three = body + "\nhttps://example.net/x"
    assert not pre_send_check("jo@example.org", "Re: hi", three, kind="reply")


def test_autopilot_allows_exact_signature_links_only():
    c = cfg(sign_off="Sam, Acme Ltd", reply_lines=[SITE, PROFILE])
    signed = with_reply_signature("Thursday works.", c)
    assert autopilot_review("Re: hi", signed, c) == []
    other = autopilot_review("Re: hi", "See https://www.linkedin.com/in/someone-else", c)
    assert other and "linkedin.com" in other[0]

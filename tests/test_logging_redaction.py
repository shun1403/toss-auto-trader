import json
import logging

import pytest

from toss_trader.logsetup import REDACTED, configure_logging, get_logger, register_secret

FAKE_SECRET = "zx9-Very-Secret-Client-Key-42"
FAKE_TOKEN = "eyJhbGciOiJIUzI1NiJ9.payload.sig"
FAKE_ACCOUNT = "98765432101"


@pytest.fixture
def captured(capsys):
    configure_logging(json_output=True, level=logging.DEBUG, force=True)
    register_secret(FAKE_SECRET)
    yield capsys


def _lines(capsys):
    out = capsys.readouterr()
    return [json.loads(line) for line in (out.out + out.err).splitlines() if line.strip()]


def test_registered_secret_is_redacted_anywhere(captured):
    log = get_logger("t")
    log.info("connecting", detail=f"key={FAKE_SECRET}", nested={"x": [FAKE_SECRET]})
    text = json.dumps(_lines(captured), ensure_ascii=False)
    assert FAKE_SECRET not in text
    assert REDACTED in text


def test_sensitive_keys_are_redacted(captured):
    log = get_logger("t")
    log.info(
        "request",
        headers={"Authorization": f"Bearer {FAKE_TOKEN}", "X-Tossinvest-Account": "17"},
        access_token=FAKE_TOKEN,
        client_secret="whatever",
    )
    text = json.dumps(_lines(captured), ensure_ascii=False)
    assert FAKE_TOKEN not in text
    assert "whatever" not in text


def test_bearer_token_in_free_text_is_redacted(captured):
    get_logger("t").warning(f"raw header was Bearer {FAKE_TOKEN} oops")
    text = json.dumps(_lines(captured), ensure_ascii=False)
    assert FAKE_TOKEN not in text


def test_account_number_is_masked_to_last_two(captured):
    get_logger("t").info("account", account_number=FAKE_ACCOUNT, accountNo=FAKE_ACCOUNT)
    records = _lines(captured)
    assert records[0]["account_number"] == "*********01"
    assert records[0]["accountNo"] == "*********01"
    assert FAKE_ACCOUNT not in json.dumps(records)


def test_stdlib_logging_also_redacted(captured):
    logging.getLogger("httpx").info("token %s", FAKE_SECRET)
    text = json.dumps(_lines(captured), ensure_ascii=False)
    assert FAKE_SECRET not in text


def test_exception_messages_are_redacted(captured):
    log = get_logger("t")
    try:
        raise RuntimeError(f"failed with {FAKE_SECRET}")
    except RuntimeError:
        log.exception("boom")
    text = json.dumps(_lines(captured), ensure_ascii=False)
    assert FAKE_SECRET not in text

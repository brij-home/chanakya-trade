"""Deterministic Flattrade adapter tests; no broker credentials or network needed."""

from __future__ import annotations

import json

import pytest

from brokers import flattrade
from brokers.flattrade import FlattradeAPI


class _Response:
    def __init__(self, payload, text=""):
        self._payload = payload
        self.text = text or (
            json.dumps(payload) if isinstance(payload, (dict, list)) else str(payload)
        )

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


@pytest.fixture(autouse=True)
def _isolate_flattrade_token(tmp_path, monkeypatch):
    test_token_file = tmp_path / "flattrade.json"
    monkeypatch.setattr(flattrade, "TOKEN_FILE", test_token_file)
    flattrade._reset_auth_backoff()
    yield
    flattrade._reset_auth_backoff()


def test_is_authenticated_applies_backoff_on_invalid_ip(monkeypatch):
    """Repeated is_authenticated() polls must respect cooldown after INVALID_IP rejection."""
    broker = FlattradeAPI(
        user_id="FT100",
        password="pwd",
        totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        api_key="FT_API_KEY",
        api_secret="FT_API_SECRET",
    )
    calls = 0

    def fail_login():
        nonlocal calls
        calls += 1
        raise RuntimeError("Flattrade token exchange rejected: Invalid Input : INVALID_IP")

    monkeypatch.setattr(broker, "complete_login", fail_login)
    assert broker.is_authenticated() is False
    assert broker.is_authenticated() is False
    assert broker.is_authenticated() is False
    assert calls == 1


def test_missing_credentials_fails_closed(monkeypatch):
    for key in (
        "FLATTRADE_USER_ID",
        "FLATTRADE_PASSWORD",
        "FLATTRADE_TOTP_SECRET",
        "FLATTRADE_API_KEY",
        "FLATTRADE_API_SECRET",
    ):
        monkeypatch.delenv(key, raising=False)
    broker = FlattradeAPI()
    with pytest.raises(RuntimeError, match="Flattrade credentials incomplete"):
        broker.complete_login(two_fa="123456")
    assert broker.is_authenticated() is False


def test_missing_totp_secret_fails_closed(monkeypatch):
    broker = FlattradeAPI(
        user_id="FT100",
        password="secretpassword",
        api_key="apikey123",
        api_secret="apisecret456",
        totp_secret="",
    )
    with pytest.raises(RuntimeError, match="requires FLATTRADE_TOTP_SECRET"):
        broker.complete_login()
    assert broker.is_authenticated() is False


def test_headless_login_persists_session_and_normalizes_profile(tmp_path, monkeypatch):
    token_file = tmp_path / "flattrade.json"
    monkeypatch.setattr(flattrade, "TOKEN_FILE", token_file)
    broker = FlattradeAPI(
        user_id="FT100",
        password="pwd",
        totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        api_key="FT_API_KEY",
        api_secret="FT_API_SECRET",
    )

    posted = []

    def mock_httpx_post(url, **kwargs):
        posted.append((url, kwargs))
        if "auth/session" in url:
            return _Response({}, text="test-sid-token-xyz")
        elif "ftauth" in url:
            return _Response(
                {
                    "RedirectURL": "https://httpbin.org/get?code=auth_code_999&client=FT100",
                }
            )
        elif "trade/apitoken" in url:
            return _Response(
                {
                    "stat": "Ok",
                    "token": "valid_session_token_12345",
                }
            )
        raise ValueError(f"Unexpected url: {url}")

    monkeypatch.setattr(flattrade.httpx, "post", mock_httpx_post)

    # Mock _post for profile query
    def mock_internal_post(endpoint, payload=None):
        if endpoint == "UserDetails":
            return {
                "stat": "Ok",
                "actid": "FT100",
                "uname": "Quant Trader",
                "email": "trader@example.com",
            }
        return {"stat": "Ok"}

    monkeypatch.setattr(broker, "_post", mock_internal_post)

    profile = broker.complete_login()
    assert profile.user_id == "FT100"
    assert profile.broker == "FLATTRADE"
    assert profile.name == "Quant Trader"
    assert profile.email == "trader@example.com"
    assert broker.is_authenticated() is True

    saved = json.loads(token_file.read_text(encoding="utf-8"))
    assert saved["token"] == "valid_session_token_12345"
    assert saved["user_id"] == "FT100"
    assert len(posted) == 3


def test_login_rejected_by_authapi(monkeypatch):
    broker = FlattradeAPI(
        user_id="FT100",
        password="pwd",
        totp_secret="JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
        api_key="FT_API_KEY",
        api_secret="FT_API_SECRET",
    )

    def mock_httpx_post(url, **kwargs):
        if "auth/session" in url:
            return _Response({}, text="sid-123")
        elif "ftauth" in url:
            return _Response({"emsg": "Invalid TOTP or credentials"})
        raise ValueError(f"Unexpected url: {url}")

    monkeypatch.setattr(flattrade.httpx, "post", mock_httpx_post)

    with pytest.raises(RuntimeError, match="Invalid TOTP or credentials"):
        broker.complete_login()


def test_get_quote_and_positions_normalization(monkeypatch):
    broker = FlattradeAPI(user_id="FT100", api_key="AK", api_secret="AS")
    broker._token = "tok"
    broker._token_date = flattrade._today_ist()

    def mock_post(endpoint, payload=None):
        if endpoint == "SearchScrip":
            return {
                "stat": "Ok",
                "values": [
                    {
                        "exch": "NFO",
                        "token": "45678",
                        "tsym": "NIFTY24DEC24200CE",
                        "ls": "50",
                        "ti": "0.05",
                    }
                ],
            }
        elif endpoint == "GetQuotes":
            return {
                "stat": "Ok",
                "lp": "24200.50",
                "c": "24100.00",
                "o": "24150.00",
                "h": "24250.00",
                "l": "24120.00",
                "v": "500000",
                "oi": "120000",
                "bp1": "24200.00",
                "sp1": "24201.00",
            }
        elif endpoint == "PositionBook":
            return [
                {
                    "stat": "Ok",
                    "tsym": "NIFTY24DEC24200CE",
                    "exch": "NFO",
                    "prd": "M",
                    "netqty": "50",
                    "rpnl": "1500.00",
                    "urmtom": "800.00",
                    "netavgprc": "120.50",
                    "lp": "136.50",
                }
            ]
        elif endpoint == "Limits":
            return {
                "stat": "Ok",
                "cash": "100000.00",
                "payin": "0.00",
                "marginused": "25000.00",
            }
        return {"stat": "Ok"}

    monkeypatch.setattr(broker, "_post", mock_post)

    quotes = broker.get_quote(["NFO:NIFTY24DEC24200CE"])
    assert "NFO:NIFTY24DEC24200CE" in quotes
    quote = quotes["NFO:NIFTY24DEC24200CE"]
    assert quote.symbol == "NFO:NIFTY24DEC24200CE"
    assert quote.ltp == 24200.50
    assert quote.change == 100.50
    assert quote.open == 24150.00

    positions = broker.get_positions()
    assert len(positions) == 1
    pos = positions[0]
    assert pos.symbol == "NIFTY24DEC24200CE"
    assert pos.quantity == 50
    assert pos.product == "NRML"
    assert pos.avg_price == 120.50
    assert pos.last_price == 136.50
    assert pos.pnl == 2300.00

    funds = broker.get_funds()
    assert funds.available_cash == 100000.00
    assert funds.used_margin == 25000.00


def test_normalize_flattrade_tick():
    from market.streaming import normalize_flattrade_tick

    raw_tick = {
        "e": "NSE",
        "tk": "26000",
        "ts": "Nifty 50",
        "lp": "25010.50",
        "bp1": "25010.00",
        "sp1": "25011.00",
        "v": "1250000",
        "oi": "450000",
    }
    event = normalize_flattrade_tick(raw_tick)
    assert event is not None
    assert event.provider == "flattrade"
    assert event.provider_symbol == "Nifty 50"
    assert event.last_price == 25010.50
    assert event.bid == 25010.00
    assert event.ask == 25011.00
    assert event.volume == 1250000
    assert event.oi == 450000
    assert event.data_state == "LIVE"
    assert event.source == "STREAM"


def test_normalize_flattrade_tick_with_atp():
    from market.streaming import normalize_flattrade_tick

    raw_tick = {
        "e": "NSE",
        "tk": "26000",
        "ts": "Nifty 50",
        "lp": "25010.50",
        "ap": "25005.20",
        "v": "100",
    }
    event = normalize_flattrade_tick(raw_tick)
    assert event is not None
    assert event.atp == 25005.20


def test_flattrade_websocket_subscription_batching(monkeypatch):
    broker = FlattradeAPI(user_id="FT100", api_key="AK", api_secret="AS")
    sent_payloads = []

    class DummyWS:
        def send(self, payload):
            sent_payloads.append(json.loads(payload))

    dummy_ws = DummyWS()
    # 60 tokens should be split into 3 chunks: 25, 25, 10
    tokens = [f"NSE|{i}" for i in range(1, 61)]
    broker._send_subscription_batches(dummy_ws, tokens, task="t", batch_size=25)

    assert len(sent_payloads) == 3
    assert sent_payloads[0]["t"] == "t"
    assert len(sent_payloads[0]["k"].split("#")) == 25
    assert len(sent_payloads[1]["k"].split("#")) == 25
    assert len(sent_payloads[2]["k"].split("#")) == 10


def test_ws_quotes_flattrade_stream_resolution(monkeypatch):
    """Verify market.quotes._ws_quotes resolves quotes directly from the Flattrade stream."""
    from market.data_events import MarketDataEvent
    from market.quotes import _ws_quotes
    from market.streaming import market_streams

    test_event = MarketDataEvent(
        canonical_instrument_id="NSE:RELIANCE",
        provider="flattrade",
        provider_symbol="RELIANCE",
        source="STREAM",
        data_state="LIVE",
        last_price=2520.50,
        volume=850000,
        bid=2520.00,
        ask=2521.00,
        atp=2515.00,
    )
    market_streams.publish(test_event)

    monkeypatch.setattr("market.quotes.get_data_broker_key", lambda: "flattrade")

    quotes = _ws_quotes(["NSE:RELIANCE"], correlation_id="cid-ft-test")
    assert "NSE:RELIANCE" in quotes
    q = quotes["NSE:RELIANCE"]
    assert q.last_price == 2520.50
    assert q.volume == 850000
    assert q.bid == 2520.00
    assert q.ask == 2521.00
    assert q.vwap == 2515.00
    assert getattr(q, "provider", "") == "flattrade"


def test_flattrade_empty_books_return_empty_lists(monkeypatch):
    """Noren returns stat=Not_Ok 'no data' for empty books; adapters must return [] instead of crashing."""
    broker = FlattradeAPI(user_id="FT100", api_key="AK", api_secret="AS")
    broker._token = "tok"
    broker._token_date = flattrade._today_ist()

    def mock_no_data(endpoint, payload=None):
        raise RuntimeError(f'Flattrade {endpoint} failed: Error Occurred : 5 "no data"')

    monkeypatch.setattr(broker, "_post", mock_no_data)
    assert broker.get_positions() == []
    assert broker.get_orders() == []
    assert broker.get_holdings() == []


def test_flattrade_eod_historical_handles_prefixed_symbol_and_json_string_rows(monkeypatch):
    """get_historical_data must not double-prefix EXCH:SYM and must parse EODChartData JSON string rows."""
    from datetime import datetime

    broker = FlattradeAPI(user_id="FT100", api_key="AK", api_secret="AS")
    broker._token = "tok"
    broker._token_date = flattrade._today_ist()

    captured = {}
    monkeypatch.setattr(
        broker,
        "_resolve_instrument",
        lambda sym: (
            captured.setdefault("resolved_arg", sym)
            and {"exch": "NSE", "token": "2885", "tsym": "RELIANCE-EQ"}
        ),
    )

    def mock_post(endpoint, payload=None):
        captured["endpoint"] = endpoint
        captured["payload"] = payload
        return [
            '{"time":"04-DEC-2026", "into":"1335.50", "inth":"1346.70", "intl":"1322.60", "intc":"1341.60", "ssboe":"1796342400", "intv":"16641669.00"}',
            '{"time":"03-DEC-2026", "into":"1320.00", "inth":"1338.00", "intl":"1315.00", "intc":"1335.70", "ssboe":"1796256000", "intv":"12000000.00"}',
        ]

    monkeypatch.setattr(broker, "_post", mock_post)

    bars = broker.get_historical_data(
        "NSE:RELIANCE-EQ",
        interval="day",
        from_date=datetime(2026, 12, 1),
        to_date=datetime(2026, 12, 6),
    )
    assert captured["resolved_arg"] == "NSE:RELIANCE-EQ"
    assert captured["endpoint"] == "EODChartData"
    assert captured["payload"]["sym"] == "NSE:RELIANCE-EQ"
    assert len(bars) == 2
    assert bars[0]["date"] == "03-DEC-2026"
    assert bars[1]["date"] == "04-DEC-2026"
    assert bars[1]["close"] == 1341.60


def test_flattrade_rejects_pre_cutoff_same_day_token(tmp_path, monkeypatch):
    """
    RCA Verification: A same-day cached token issued before 06:30 IST daily reset
    must be rejected once local IST time passes 06:30 IST so headless TOTP refreshes
    before WebSocket handshake.
    """
    from datetime import datetime, timezone

    token_file = tmp_path / "flattrade.json"
    monkeypatch.setattr(flattrade, "TOKEN_FILE", token_file)

    # 2026-12-10 09:00 IST (03:30 UTC) vs token updated_at 01:00 IST (2026-12-09T19:30:00+00:00)
    pre_cutoff_utc = datetime(2026, 12, 9, 19, 30, 0, tzinfo=timezone.utc)
    post_cutoff_utc = datetime(2026, 12, 10, 2, 0, 0, tzinfo=timezone.utc)  # 07:30 IST
    now_ist = datetime(2026, 12, 10, 9, 0, 0, tzinfo=flattrade._IST)

    class _FakeDT(datetime):
        @classmethod
        def now(cls, tz=None):
            return now_ist if tz is not None else now_ist.replace(tzinfo=None)

    monkeypatch.setattr(flattrade, "datetime", _FakeDT)
    monkeypatch.setattr(flattrade, "_today_ist", lambda: "2026-12-10")

    token_file.write_text(
        json.dumps(
            {
                "token": "stale_pre_cutoff",
                "token_date": "2026-12-10",
                "user_id": "FT100",
                "account_id": "FT100",
                "updated_at": pre_cutoff_utc.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    broker = FlattradeAPI(user_id="FT100", api_key="AK", api_secret="AS")
    assert broker._load_token() is False
    assert broker.is_authenticated(headless_retry=False) is False

    # Post-06:30 IST token is accepted cleanly
    token_file.write_text(
        json.dumps(
            {
                "token": "fresh_post_cutoff",
                "token_date": "2026-12-10",
                "user_id": "FT100",
                "account_id": "FT100",
                "updated_at": post_cutoff_utc.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    assert broker._load_token() is True
    assert broker.is_authenticated(headless_retry=False) is True


def test_flattrade_resolve_instrument_rejects_ambiguous_emultimq_and_uses_alias(monkeypatch):
    """SearchScrip substring fallback must never bind EMULTIMQ-EQ to LTIM and must resolve corporate alias LTM."""
    broker = FlattradeAPI(user_id="FT100", api_key="AK", api_secret="AS")
    broker._token = "tok"
    broker._token_date = flattrade._today_ist()
    with flattrade._CACHE_LOCK:
        flattrade._FLATTRADE_RESOLVED_CACHE.clear()

    def _mock_post_alias(endpoint, payload=None):
        stext = str((payload or {}).get("stext") or "").upper()
        if stext == "LTIM":
            return {
                "stat": "Ok",
                "values": [
                    {"exch": "NSE", "token": "25996", "tsym": "EMULTIMQ-EQ", "symname": "EMULTIMQ"}
                ],
            }
        if stext == "LTM":
            return {
                "stat": "Ok",
                "values": [{"exch": "NSE", "token": "17818", "tsym": "LTM-EQ", "symname": "LTM"}],
            }
        return {"stat": "Ok", "values": [{"exch": "NSE", "token": "99999", "tsym": "OTHER-EQ"}]}

    monkeypatch.setattr(broker, "_post", _mock_post_alias)
    resolved = broker._resolve_instrument("NSE:LTIM")
    assert resolved["tsym"] == "LTM-EQ"
    assert resolved["token"] == "17818"

    # Unrelated ambiguous candidate must fail closed rather than picking values[0]
    with flattrade._CACHE_LOCK:
        flattrade._FLATTRADE_RESOLVED_CACHE.clear()
    with pytest.raises(RuntimeError, match="could not resolve exact instrument"):
        broker._resolve_instrument("NSE:NO_SUCH_SYM")


def test_flattrade_ws_stays_idle_without_subscriptions(monkeypatch):
    """When no tick subscriptions exist and no order callback is set, Flattrade WS must not spin-connect."""
    monkeypatch.delenv("CHANAKYA_TESTING", raising=False)
    broker = FlattradeAPI(user_id="FT100", api_key="AK", api_secret="AS")
    broker._token = "tok"
    broker._token_date = flattrade._today_ist()
    monkeypatch.setattr(broker, "is_authenticated", lambda: True)

    created_urls = []

    class _FakeWebSocketApp:
        def __init__(self, url, **kwargs):
            created_urls.append(url)

        def run_forever(self, **kwargs):
            return None

    import sys
    from types import SimpleNamespace

    fake_ws_mod = SimpleNamespace(WebSocketApp=_FakeWebSocketApp)
    monkeypatch.setitem(sys.modules, "websocket", fake_ws_mod)

    broker.start_websocket(on_tick=lambda msg: None)
    import time

    time.sleep(0.15)
    broker.stop_websocket()
    assert created_urls == []


def test_flattrade_post_escapes_ampersand_for_m_and_m(monkeypatch):
    """_post must JSON-escape '&' in jData (e.g. M&M) so form encoding does not split parameters."""
    import json

    broker = FlattradeAPI(user_id="FT100", api_key="AK", api_secret="AS")
    broker._token = "tok123"
    broker._token_date = flattrade._today_ist()
    monkeypatch.setattr(broker, "is_authenticated", lambda: True)

    captured: list[str] = []

    class _FakeResp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"stat": "Ok", "values": [{"exch": "NSE", "token": "2031", "tsym": "M&M-EQ"}]}

    def _mock_client_post(url, content="", headers=None):
        captured.append(content)
        return _FakeResp()

    monkeypatch.setattr(broker._client, "post", _mock_client_post)
    res = broker._post("SearchScrip", {"exch": "NSE", "stext": "M&M"})
    assert res["stat"] == "Ok"
    assert len(captured) == 1
    body = captured[0]
    assert body.count("&") == 1
    jdata_part, jkey_part = body.split("&", 1)
    assert jkey_part == "jKey=tok123"
    assert jdata_part.startswith("jData=")
    assert "\\u0026" in jdata_part
    assert json.loads(jdata_part[len("jData=") :])["stext"] == "M&M"


def test_flattrade_resolve_fyers_futures_and_options(monkeypatch):
    """Fyers futures (YYMONFUT) and weekly options (YYMDD) must resolve exact NFO/BFO Flattrade tokens."""
    broker = FlattradeAPI(user_id="FT100", api_key="AK", api_secret="AS")
    broker._token = "tok"
    broker._token_date = flattrade._today_ist()
    with flattrade._CACHE_LOCK:
        flattrade._FLATTRADE_RESOLVED_CACHE.clear()

    def _mock_post_deriv(endpoint, payload=None):
        exch = str((payload or {}).get("exch") or "")
        stext = str((payload or {}).get("stext") or "").upper()
        if exch == "NFO" and stext == "NIFTY DEC FUT":
            return {
                "stat": "Ok",
                "values": [
                    {
                        "exch": "NFO",
                        "token": "58877",
                        "tsym": "NIFTYNXT5029DEC26F",
                        "optt": "XX",
                        "instname": "FUTIDX",
                        "symname": "NIFTYNXT50",
                        "exd": "29-DEC-2026",
                    },
                    {
                        "exch": "NFO",
                        "token": "58875",
                        "tsym": "NIFTY29DEC26F",
                        "optt": "XX",
                        "instname": "FUTIDX",
                        "symname": "NIFTY",
                        "exd": "29-DEC-2026",
                    },
                ],
            }
        if exch == "NFO" and stext == "NIFTY 25600 CE":
            return {
                "stat": "Ok",
                "values": [
                    {
                        "exch": "NFO",
                        "token": "52788",
                        "tsym": "NIFTY15DEC26C25600",
                        "dname": "NIFTY 15DEC26 25600 CE ",
                        "optt": "CE",
                        "instname": "OPTIDX",
                        "symname": "NIFTY",
                        "exd": "15-DEC-2026",
                    },
                    {
                        "exch": "NFO",
                        "token": "58620",
                        "tsym": "NIFTY22DEC26C25600",
                        "dname": "NIFTY 22DEC26 25600 CE ",
                        "optt": "CE",
                        "instname": "OPTIDX",
                        "symname": "NIFTY",
                        "exd": "22-DEC-2026",
                    },
                ],
            }
        if exch == "BFO" and stext == "SENSEX 85000 PE":
            return {
                "stat": "Ok",
                "values": [
                    {
                        "exch": "BFO",
                        "token": "825214",
                        "tsym": "SENSEX26D1785000PE",
                        "dname": "SENSEX 17 DEC 85000 PE",
                        "optt": "PE",
                        "instname": "OPTIDX",
                        "symname": "BSXOPT",
                        "exd": "17-DEC-2026",
                    }
                ],
            }
        return {"stat": "Ok", "values": []}

    monkeypatch.setattr(broker, "_post", _mock_post_deriv)
    fut = broker._resolve_instrument("NSE:NIFTY26DECFUT")
    assert fut == {"exch": "NFO", "token": "58875", "tsym": "NIFTY29DEC26F"}

    opt_nfo = broker._resolve_instrument("NSE:NIFTY26D1525600CE")
    assert opt_nfo == {"exch": "NFO", "token": "52788", "tsym": "NIFTY15DEC26C25600"}

    opt_bfo = broker._resolve_instrument("BSE:SENSEX26D1785000PE")
    assert opt_bfo == {"exch": "BFO", "token": "825214", "tsym": "SENSEX26D1785000PE"}


def test_flattrade_options_chain_explicit_expiry_anchors_exact_expiry_and_rejects_mismatch(
    monkeypatch,
):
    """Explicit expiry option chains must bind to the exact expiry anchor and drop mismatched rows."""
    from brokers.flattrade import _CACHE_LOCK, _FLATTRADE_FUT_TSYM_CACHE

    with _CACHE_LOCK:
        _FLATTRADE_FUT_TSYM_CACHE.clear()

    broker = FlattradeAPI(user_id="FT100", api_key="AK", api_secret="AS")
    broker._token = "tok"
    broker._token_date = flattrade._today_ist()
    monkeypatch.setattr("market.websocket.ws_manager.get_tick", lambda sym: {"ltp": 25750.0})

    captured_payloads = []

    def _mock_post_oc(endpoint, payload=None):
        captured_payloads.append((endpoint, dict(payload or {})))
        stext = str((payload or {}).get("stext") or "").upper()
        if endpoint == "SearchScrip":
            if "15DEC26" in stext or "25750 CE" in stext:
                return {
                    "stat": "Ok",
                    "values": [
                        {
                            "exch": "NFO",
                            "token": "52800",
                            "tsym": "NIFTY15DEC26C25750",
                            "optt": "CE",
                            "symname": "NIFTY",
                            "exd": "15-DEC-2026",
                        }
                    ],
                }
            return {"stat": "Ok", "values": []}
        if endpoint == "GetOptionChain":
            return {
                "stat": "Ok",
                "values": [
                    {
                        "token": "52800",
                        "tsym": "NIFTY15DEC26C25750",
                        "optt": "CE",
                        "strprc": "25750",
                        "ls": "65",
                        "lp": "195.0",
                        "oi": "120000",
                        "v": "50000",
                    },
                    {
                        "token": "64067",
                        "tsym": "NIFTY29DEC26C25750",
                        "optt": "CE",
                        "strprc": "25750",
                        "ls": "65",
                        "lp": "360.0",
                        "oi": "220000",
                        "v": "90000",
                    },
                ],
            }
        return {"stat": "Ok", "values": []}

    monkeypatch.setattr(broker, "_post", _mock_post_oc)
    chain = broker.get_options_chain("NIFTY", expiry="2026-12-15")
    oc_calls = [p for ep, p in captured_payloads if ep == "GetOptionChain"]
    assert len(oc_calls) == 1
    assert oc_calls[0]["tsym"] == "NIFTY15DEC26C25750"
    assert oc_calls[0]["exd"] == "15-DEC-2026"
    assert len(chain) == 1
    assert chain[0].symbol == "NIFTY15DEC26C25750"
    assert chain[0].expiry == "2026-12-15"


def test_flattrade_ws_canonical_symbol_and_tradebook_parity(monkeypatch):
    """WS reverse mapping must preserve canonical symbol and get_trade_history/get_orders must stay normalized."""
    from market.streaming import normalize_flattrade_tick

    broker = FlattradeAPI(user_id="FT100", api_key="AK", api_secret="AS")
    broker._token = "tok"
    broker._token_date = flattrade._today_ist()
    with flattrade._CACHE_LOCK:
        flattrade._FLATTRADE_RESOLVED_CACHE.clear()

    def _mock_post(endpoint, payload=None):
        if endpoint == "SearchScrip":
            return {
                "stat": "Ok",
                "values": [
                    {
                        "exch": "NFO",
                        "token": "58875",
                        "tsym": "NIFTY29DEC26F",
                        "optt": "XX",
                        "instname": "FUTIDX",
                        "symname": "NIFTY",
                        "exd": "29-DEC-2026",
                    }
                ],
            }
        if endpoint == "OrderBook":
            return [
                {
                    "stat": "Ok",
                    "norenordno": "2612110001",
                    "tsym": "NIFTY29DEC26F",
                    "exch": "NFO",
                    "trantype": "B",
                    "qty": "65",
                    "prctyp": "SL-LMT",
                    "prd": "M",
                    "status": "TRIGGER PENDING",
                    "prc": "25700",
                    "fillshares": "0",
                }
            ]
        if endpoint == "TradeBook":
            return [
                {
                    "stat": "Ok",
                    "norenordno": "2612110002",
                    "flid": "TRD999",
                    "tsym": "NIFTY29DEC26F",
                    "exch": "NFO",
                    "trantype": "B",
                    "flqty": "65",
                    "flprc": "25710.5",
                    "prd": "M",
                    "fltm": "11-12-2026 09:20:01",
                }
            ]
        return {"stat": "Ok"}

    monkeypatch.setattr(broker, "_post", _mock_post)
    resolved = broker._resolve_instrument("NSE:NIFTY26DECFUT")
    assert resolved["tsym"] == "NIFTY29DEC26F"
    assert broker.get_symbol_for_token("58875", "NFO") == "NIFTY29DEC26F"
    assert broker.get_canonical_symbol_for_token("58875", "NFO") == "NSE:NIFTY26DECFUT"

    ev = normalize_flattrade_tick(
        {
            "e": "NFO",
            "tk": "58875",
            "ts": broker.get_symbol_for_token("58875", "NFO"),
            "canonical_symbol": broker.get_canonical_symbol_for_token("58875", "NFO"),
            "lp": "25720.0",
        }
    )
    assert ev is not None
    assert ev.provider_symbol == "NIFTY29DEC26F"
    assert ev.canonical_instrument_id == "NSE:NIFTY26DECFUT"

    orders = broker.get_orders()
    assert len(orders) == 1
    assert orders[0].status == "TRIGGER_PENDING"

    trades = broker.get_trade_history()
    assert len(trades) == 1
    assert trades[0]["trade_id"] == "TRD999"
    assert trades[0]["quantity"] == 65
    assert trades[0]["price"] == 25710.5

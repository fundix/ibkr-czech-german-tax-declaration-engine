# tests/test_audit_2026_11_group_f2.py
"""
Audit 2026-11, group F2: rate sources, prices and the compute cache.

* V07 — for a day ČNB fixes no rate (weekend, holiday) the rate was
  returned under the day asked for, so ``fx_date_used`` named a Saturday and
  the record carried no note of the substitute rate.
* X06 — the ČNB and ECB providers could not tell a request that failed from
  a day without a rate: during an outage, a working day D silently got the
  rate of D-1, recorded as an ordinary weekend fallback.
* X08 — the ECB provider stored "no rate" (None) on every failure, and on a
  query made before the day's publication; later runs skipped that day.
* X10 — the uniform-rate provider had no CNH→CNY alias, so CNH items got no
  rate in the uniform mode.
* X09 — valuing a merger dated today stored a missing close as null, or the
  live intraday price as the close, and never refreshed either.
* W02 — the compute cache reused runs computed by other code whenever
  nobody remembered to bump the manual fingerprint version.
* D06 — run ids had one-second resolution; two runs started in the same
  second shared one directory.

All figures are synthetic. No test reaches the network or the real cache/.
"""
import datetime as dt
import json
from datetime import date
from decimal import Decimal

import pytest
import requests

import src.config as config
import src.utils.cnb_exchange_rate_provider as cnb_module
import src.utils.exchange_rate_provider as ecb_module
import src.webapp.services as services
from src.countries.cz.fx_policy import (
    CzCurrencyConverter,
    CzFxMode,
    CzFxPolicyConfig,
)
from src.countries.cz.uniform_rates import CzUniformRateProvider
from src.utils.cnb_exchange_rate_provider import CNBExchangeRateProvider
from src.utils.exchange_rate_provider import ECBExchangeRateProvider
from src.utils.historical_price_provider import HistoricalPriceProvider
from src.webapp.services import RunService
from tests.test_webapp_services import _seed_synthetic_year


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _response(status: int, body: bytes, url: str = "https://example.invalid/") -> requests.Response:
    """A real ``requests.Response`` with the given status and body."""
    resp = requests.Response()
    resp.status_code = status
    resp._content = body
    resp.url = url
    resp.encoding = "utf-8"
    resp.reason = "synthetic"
    return resp


def _cnb_sheet(day: date, usd: str, eur: str) -> str:
    """A ČNB sheet as the text API prints it (CZK per unit, decimal comma)."""
    return (
        f"{day:%d.%m.%Y} #1\n"
        "země|měna|množství|kód|kurz\n"
        f"EMU|euro|1|EUR|{eur}\n"
        f"USA|dolar|1|USD|{usd}\n"
    )


def _cnb_answers(monkeypatch, sheets):
    """Make ČNB answer each date with the sheet ``sheets`` names for it.

    ``sheets`` maps the date asked for to a sheet text, or to an exception
    to raise. A date it does not name fails as a dead connection would.
    Returns the list of dates asked for.
    """
    asked = []

    def fake_get(url, timeout=None, **kwargs):
        day = dt.datetime.strptime(url.rsplit("=", 1)[1], "%d.%m.%Y").date()
        asked.append(day)
        answer = sheets.get(day, requests.ConnectionError("ČNB unreachable"))
        if isinstance(answer, Exception):
            raise answer
        return _response(200, answer.encode("utf-8"), url)

    monkeypatch.setattr(cnb_module.requests, "get", fake_get)
    return asked


def _seed_cnb_cache(path, day: date, usd: str, eur: str, sheet: date = None) -> None:
    """A cache entry stamped the way the provider stamps it."""
    entry = {
        "USD": str(Decimal(1) / Decimal(usd.replace(",", "."))),
        "EUR": str(Decimal(1) / Decimal(eur.replace(",", "."))),
        "_sheet": (sheet or day).isoformat(),
    }
    path.write_text(json.dumps({day.isoformat(): entry}), encoding="utf-8")


PREV_FRI = date(2025, 3, 21)
SUN = date(2025, 3, 23)
TUE = date(2025, 3, 25)
WED = date(2025, 3, 26)
USD_PREV_FRI = Decimal(1) / Decimal("20.000")
USD_TUE = Decimal(1) / Decimal("21.000")
USD_WED = Decimal(1) / Decimal("22.000")


# ---------------------------------------------------------------------------
# V07 — the date of the sheet, not the date asked for
# ---------------------------------------------------------------------------

class TestV07RateCarriesTheDateOfItsSheet:
    def test_a_weekend_rate_is_dated_by_its_sheet(self, tmp_path, monkeypatch):
        _cnb_answers(monkeypatch, {SUN: _cnb_sheet(PREV_FRI, "20,000", "23,000")})
        cache = tmp_path / "cnb.json"
        provider = CNBExchangeRateProvider(cache_file_path=str(cache))

        fetched = provider.get_rate_info(SUN, "USD")
        from_cache = provider.get_rate_info(SUN, "USD")
        from_disk = CNBExchangeRateProvider(cache_file_path=str(cache)).get_rate_info(SUN, "USD")

        assert fetched == from_cache == from_disk == (USD_PREV_FRI, PREV_FRI)

    def test_a_holiday_rate_is_dated_by_its_sheet(self, tmp_path, monkeypatch):
        holiday = date(2025, 10, 28)    # a Tuesday; ČNB fixes no rate
        monday = date(2025, 10, 27)
        _cnb_answers(monkeypatch, {holiday: _cnb_sheet(monday, "21,500", "24,500")})
        provider = CNBExchangeRateProvider(cache_file_path=str(tmp_path / "cnb.json"))

        rate, rate_date = provider.get_rate_info(holiday, "USD")

        assert rate_date == monday
        assert rate == Decimal(1) / Decimal("21.500")

    def test_the_record_names_the_sheet_and_notes_the_substitute(
            self, tmp_path, monkeypatch):
        _cnb_answers(monkeypatch, {SUN: _cnb_sheet(PREV_FRI, "20,000", "23,000")})
        provider = CNBExchangeRateProvider(cache_file_path=str(tmp_path / "cnb.json"))
        converter = CzCurrencyConverter(provider=provider, policy=CzFxPolicyConfig())

        record = converter.convert_to_czk(Decimal("100"), "USD", SUN)

        assert record.converted_amount_czk == Decimal("2000")
        assert record.event_date == SUN.isoformat()
        assert record.fx_date_used == PREV_FRI.isoformat()
        assert PREV_FRI.isoformat() in (record.conversion_note or "")

    def test_a_day_with_its_own_sheet_keeps_its_date(self, tmp_path, monkeypatch):
        _cnb_answers(monkeypatch, {WED: _cnb_sheet(WED, "22,000", "25,000")})
        provider = CNBExchangeRateProvider(cache_file_path=str(tmp_path / "cnb.json"))

        assert provider.get_rate_info(WED, "USD") == (USD_WED, WED)


# ---------------------------------------------------------------------------
# X06 — a failed request is not a day without a rate (ČNB)
# ---------------------------------------------------------------------------

class TestX06CnbOutageIsNotAFallback:
    def test_an_outage_on_a_working_day_gives_no_rate(self, tmp_path, monkeypatch):
        cache = tmp_path / "cnb.json"
        _seed_cnb_cache(cache, TUE, "21,000", "24,000")
        _cnb_answers(monkeypatch, {})   # ČNB does not answer at all
        provider = CNBExchangeRateProvider(cache_file_path=str(cache))

        # Wednesday has a sheet of its own; Tuesday's is not its rate.
        assert provider.get_rate_info(WED, "USD") is None
        # Asked again a moment later, still not Tuesday's rate.
        assert provider.get_rate_info(WED, "USD") is None

    def test_an_unreadable_answer_is_a_failure_too(self, tmp_path, monkeypatch):
        cache = tmp_path / "cnb.json"
        _seed_cnb_cache(cache, TUE, "21,000", "24,000")
        _cnb_answers(monkeypatch, {WED: "<html><body>Service unavailable</body></html>"})
        provider = CNBExchangeRateProvider(cache_file_path=str(cache))

        assert provider.get_rate_info(WED, "USD") is None

    def test_the_conversion_fails_instead_of_using_the_day_before(
            self, tmp_path, monkeypatch):
        cache = tmp_path / "cnb.json"
        _seed_cnb_cache(cache, TUE, "21,000", "24,000")
        _cnb_answers(monkeypatch, {})
        provider = CNBExchangeRateProvider(cache_file_path=str(cache))
        converter = CzCurrencyConverter(provider=provider, policy=CzFxPolicyConfig())

        assert converter.convert_to_czk(Decimal("100"), "USD", WED) is None

    def test_a_weekend_needs_no_sheet_of_its_own(self, tmp_path, monkeypatch):
        cache = tmp_path / "cnb.json"
        _seed_cnb_cache(cache, PREV_FRI, "20,000", "23,000")
        _cnb_answers(monkeypatch, {})
        provider = CNBExchangeRateProvider(cache_file_path=str(cache))

        # ČNB never fixes a rate on a Saturday or a Sunday: Friday's sheet is
        # Sunday's rate whether or not ČNB could be asked.
        assert provider.get_rate_info(SUN, "USD") == (USD_PREV_FRI, PREV_FRI)

    def test_once_cnb_is_back_the_day_gets_its_own_rate(self, tmp_path, monkeypatch):
        cache = tmp_path / "cnb.json"
        _seed_cnb_cache(cache, TUE, "21,000", "24,000")
        _cnb_answers(monkeypatch, {})
        CNBExchangeRateProvider(cache_file_path=str(cache)).get_rate_info(WED, "USD")

        _cnb_answers(monkeypatch, {WED: _cnb_sheet(WED, "22,000", "25,000")})
        provider = CNBExchangeRateProvider(cache_file_path=str(cache))

        assert provider.get_rate_info(WED, "USD") == (USD_WED, WED)


# ---------------------------------------------------------------------------
# X06 + X08 — ECB
# ---------------------------------------------------------------------------

ECB_TUE = date(2024, 3, 5)
ECB_WED = date(2024, 3, 6)
ECB_THU = date(2024, 3, 7)


def _ecb_payload(day: date, rate: str) -> bytes:
    """An SDMX-JSON answer with one observation, as the ECB API sends it."""
    return json.dumps({
        "dataSets": [{"series": {"0:0:0:0:0": {"observations": {"0": [float(rate)]}}}}],
        "structure": {"dimensions": {"observation": [
            {"id": "TIME_PERIOD", "values": [{"id": day.isoformat()}]}]}},
    }).encode()


def _ecb_answers(monkeypatch, answers):
    """Make the ECB API answer each date as ``answers`` says.

    A value is a rate string (an observation), an int (an HTTP status with no
    data), the string ``"garbage"`` (an unreadable page) or an exception to
    raise. A date not named answers 404 — ECB's "no results" for a day
    without a rate.
    """
    def fake_get(url, timeout=None, headers=None, **kwargs):
        start = url.split("startPeriod=", 1)[1].split("&", 1)[0]
        day = date.fromisoformat(start)
        answer = answers.get(day, 404)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return _response(answer, b"No results found.", url)
        if answer == "garbage":
            return _response(200, b"<html>maintenance</html>", url)
        return _response(200, _ecb_payload(day, answer), url)

    monkeypatch.setattr(ecb_module.requests, "get", fake_get)


def _seed_ecb_cache(path, entries) -> None:
    path.write_text(json.dumps({d.isoformat(): {"USD": r} for d, r in entries.items()}),
                    encoding="utf-8")


FAILURES = [
    pytest.param(requests.ConnectionError("ECB unreachable"), id="connection"),
    pytest.param(503, id="http-503"),
    pytest.param("garbage", id="unreadable"),
]


class TestX06EcbOutageIsNotAFallback:
    @pytest.mark.parametrize("failure", FAILURES)
    def test_an_outage_on_a_working_day_gives_no_rate(
            self, tmp_path, monkeypatch, failure):
        cache = tmp_path / "ecb.json"
        _seed_ecb_cache(cache, {ECB_TUE: "1.0850"})
        _ecb_answers(monkeypatch, {ECB_WED: failure})
        provider = ECBExchangeRateProvider(cache_file_path=str(cache))

        assert provider.get_rate(ECB_WED, "USD") is None

    def test_a_weekend_needs_no_rate_of_its_own(self, tmp_path, monkeypatch):
        cache = tmp_path / "ecb.json"
        friday = date(2024, 3, 8)
        _seed_ecb_cache(cache, {friday: "1.0950"})
        _ecb_answers(monkeypatch, {date(2024, 3, 10): requests.ConnectionError("down"),
                                   date(2024, 3, 9): requests.ConnectionError("down")})
        provider = ECBExchangeRateProvider(cache_file_path=str(cache))

        assert provider.get_rate(date(2024, 3, 10), "USD") == Decimal("1.0950")


class TestX08EcbStoresNoRateOnlyWhenEcbSaysSo:
    @pytest.mark.parametrize("failure", FAILURES)
    def test_a_failure_is_not_stored(self, tmp_path, monkeypatch, failure):
        cache = tmp_path / "ecb.json"
        _ecb_answers(monkeypatch, {ECB_WED: failure})
        provider = ECBExchangeRateProvider(cache_file_path=str(cache))

        provider.get_rate(ECB_WED, "USD")

        assert "USD" not in provider.rates_cache.get(ECB_WED.isoformat(), {})
        on_disk = json.loads(cache.read_text()) if cache.exists() else {}
        assert "USD" not in on_disk.get(ECB_WED.isoformat(), {})

    def test_a_day_that_failed_earlier_is_not_skipped_later(self, tmp_path, monkeypatch):
        cache = tmp_path / "ecb.json"
        _seed_ecb_cache(cache, {ECB_TUE: "1.0850"})
        _ecb_answers(monkeypatch, {ECB_WED: requests.ConnectionError("down")})
        ECBExchangeRateProvider(cache_file_path=str(cache)).get_rate(ECB_WED, "USD")

        # Later ECB answers: Thursday has no rate (as on a TARGET holiday),
        # so the lookup falls back to Wednesday, which it must now ask for.
        _ecb_answers(monkeypatch, {ECB_WED: "1.0900"})
        provider = ECBExchangeRateProvider(cache_file_path=str(cache))

        assert provider.get_rate(ECB_THU, "USD") == Decimal("1.09")

    def test_a_past_day_without_a_rate_is_stored_as_such(self, tmp_path, monkeypatch):
        cache = tmp_path / "ecb.json"
        _ecb_answers(monkeypatch, {ECB_WED: "1.0900"})
        provider = ECBExchangeRateProvider(cache_file_path=str(cache))

        assert provider.get_rate(ECB_THU, "USD") == Decimal("1.09")
        # ECB answered that Thursday has no rate: final for a past day.
        assert provider.rates_cache[ECB_THU.isoformat()]["USD"] is None

    def test_today_before_publication_is_not_stored(self, tmp_path, monkeypatch):
        today = date.today()
        cache = tmp_path / "ecb.json"
        _ecb_answers(monkeypatch, {})   # nothing published yet, for any day
        provider = ECBExchangeRateProvider(cache_file_path=str(cache))

        provider.get_rate(today, "USD")

        assert "USD" not in provider.rates_cache.get(today.isoformat(), {})


# ---------------------------------------------------------------------------
# X10 — CNH in the uniform mode
# ---------------------------------------------------------------------------

class TestX10UniformCnh:
    def test_cnh_takes_the_cny_uniform_rate(self):
        provider = CzUniformRateProvider()
        day = date(2025, 6, 16)

        assert provider.get_rate(day, "CNY") is not None
        assert provider.get_rate(day, "CNH") == provider.get_rate(day, "CNY")
        assert provider.get_rate(day, "cnh") == provider.get_rate(day, "CNY")
        assert provider.get_currency_code_mapping().get("CNH") == "CNY"

    def test_a_cnh_amount_converts_in_the_uniform_mode(self):
        policy = CzFxPolicyConfig(mode=CzFxMode.UNIFORM, source="gfr-jednotny-kurz")
        converter = CzCurrencyConverter(provider=CzUniformRateProvider(), policy=policy)

        cnh = converter.convert_to_czk(Decimal("100"), "CNH", date(2025, 6, 16))
        cny = converter.convert_to_czk(Decimal("100"), "CNY", date(2025, 6, 16))

        assert cnh is not None
        assert cnh.converted_amount_czk == cny.converted_amount_czk
        assert cnh.original_currency == "CNH"


# ---------------------------------------------------------------------------
# X09 — a close that does not exist yet
# ---------------------------------------------------------------------------

MERGER_DAY = date(2026, 6, 10)     # a Wednesday
DAY_BEFORE = date(2026, 6, 9)


class _Clock:
    def __init__(self, today):
        self.today = today

    def __call__(self):
        return self.today


def _cached_closes(path, symbol="SYNA"):
    if not path.exists():
        return {}
    return (json.loads(path.read_text()).get(symbol) or {}).get("closes") or {}


class TestX09MergerDatedToday:
    def _provider(self, tmp_path, bars, clock):
        calls = []

        def fetcher(symbol, start, end):
            calls.append((start, end))
            return ({d: p for d, p in bars.items() if start <= d <= end}, "USD")

        provider = HistoricalPriceProvider(
            fetcher=fetcher,
            overrides_path=tmp_path / "no-overrides.json",
            cache_file_path=tmp_path / "closes.json",
            today=clock,
        )
        return provider, calls

    def test_no_close_before_the_session_is_over(self, tmp_path):
        clock = _Clock(MERGER_DAY)
        bars = {DAY_BEFORE: Decimal("40.00")}      # no bar for today yet
        provider, _ = self._provider(tmp_path, bars, clock)

        assert provider.get_close("SYNA", "USD", MERGER_DAY) is None
        assert MERGER_DAY.isoformat() not in _cached_closes(tmp_path / "closes.json")

        # The next day the session is over and its close is taken.
        clock.today = MERGER_DAY + dt.timedelta(days=1)
        bars[MERGER_DAY] = Decimal("41.50")
        quote = provider.get_close("SYNA", "USD", MERGER_DAY)

        assert quote is not None
        assert (quote.price_date, quote.price) == (MERGER_DAY, Decimal("41.50"))

    def test_a_live_price_is_never_kept_as_the_close(self, tmp_path):
        clock = _Clock(MERGER_DAY)
        # Mid-session, Yahoo already shows a bar for today: the live price.
        bars = {DAY_BEFORE: Decimal("40.00"), MERGER_DAY: Decimal("39.10")}
        provider, _ = self._provider(tmp_path, bars, clock)

        assert provider.get_close("SYNA", "USD", MERGER_DAY) is None
        assert MERGER_DAY.isoformat() not in _cached_closes(tmp_path / "closes.json")

        clock.today = MERGER_DAY + dt.timedelta(days=1)
        bars[MERGER_DAY] = Decimal("41.50")         # the real close
        quote = provider.get_close("SYNA", "USD", MERGER_DAY)

        assert quote.price == Decimal("41.50")

    def test_a_closed_day_is_valued_as_before(self, tmp_path):
        clock = _Clock(MERGER_DAY + dt.timedelta(days=1))
        bars = {DAY_BEFORE: Decimal("40.00"), MERGER_DAY: Decimal("41.50")}
        provider, calls = self._provider(tmp_path, bars, clock)

        quote = provider.get_close("SYNA", "USD", MERGER_DAY)

        assert (quote.price_date, quote.price) == (MERGER_DAY, Decimal("41.50"))
        assert calls and all(end <= MERGER_DAY for _, end in calls)


# ---------------------------------------------------------------------------
# W02 — the compute cache follows the code
# ---------------------------------------------------------------------------

@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CLASSIFICATION_CACHE_FILE_PATH",
                        str(tmp_path / "classifications.json"))
    svc = RunService(data_dir=tmp_path / "data", runs_dir=tmp_path / "runs")
    yield svc
    svc.runner.shutdown(wait=False)


def _seed_cached_run(svc: RunService, run_id: str, fingerprint: str, **extra) -> None:
    run_dir = svc.runs_dir / run_id
    run_dir.mkdir(parents=True)
    meta = {
        "run_id": run_id,
        "tax_year": 2024,
        "fx_mode": "daily",
        "pairing_method": "fifo",
        "modes": ["daily"],
        "created_at": "2026-06-01T10:00:00+00:00",
        "notes": [],
        "input_fingerprint": fingerprint,
        "fingerprint_version": services._FINGERPRINT_VERSION,
        **extra,
    }
    (run_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    (run_dir / "result.daily.json").write_text("{}", encoding="utf-8")


class TestW02CodeFingerprint:
    def test_it_follows_every_python_source(self, tmp_path):
        root = tmp_path / "src"
        (root / "engine").mkdir(parents=True)
        (root / "engine" / "calc.py").write_text("RATE = 1\n")
        (root / "webapp").mkdir()
        (root / "webapp" / "page.html").write_text("<p>1</p>")
        before = services._code_fingerprint(root)

        (root / "webapp" / "page.html").write_text("<p>2</p>")
        (root / "engine" / "__pycache__").mkdir()
        (root / "engine" / "__pycache__" / "calc.cpython-313.pyc").write_bytes(b"\0")
        assert services._code_fingerprint(root) == before

        (root / "engine" / "calc.py").write_text("RATE = 2\n")
        assert services._code_fingerprint(root) != before

    def test_a_run_made_by_other_code_is_not_reused(self, service):
        _seed_synthetic_year(service, 2024)
        fp = service._input_fingerprint(2024, "daily", "fifo")
        _seed_cached_run(service, "2024-20260601-100000", fp,
                         code_fingerprint="0" * 16)

        assert service.find_cached_run(2024, "daily", "fifo") is None

    def test_a_run_from_before_the_code_stamp_is_not_reused(self, service):
        _seed_synthetic_year(service, 2024)
        fp = service._input_fingerprint(2024, "daily", "fifo")
        _seed_cached_run(service, "2024-20260601-100000", fp)

        assert service.find_cached_run(2024, "daily", "fifo") is None

    def test_a_run_made_by_this_code_is_reused(self, service):
        _seed_synthetic_year(service, 2024)
        fp = service._input_fingerprint(2024, "daily", "fifo")
        _seed_cached_run(service, "2024-20260601-100000", fp,
                         code_fingerprint=services._CODE_FINGERPRINT)

        assert service.find_cached_run(2024, "daily", "fifo") == "2024-20260601-100000"


# ---------------------------------------------------------------------------
# D06 — run ids within one second
# ---------------------------------------------------------------------------

class _FrozenDatetime(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        frozen = dt.datetime(2026, 12, 2, 10, 15, 0)
        return frozen.replace(tzinfo=tz) if tz else frozen


class TestD06RunIdsAreUnique:
    def test_two_runs_started_in_one_second_get_their_own_ids(
            self, service, monkeypatch):
        _seed_synthetic_year(service, 2024)
        monkeypatch.setattr(services, "datetime", _FrozenDatetime)
        monkeypatch.setattr(service.runner, "submit", lambda *a, **k: "job")

        _, first = service.start_run(2024, "daily", force=True)
        _, second = service.start_run(2024, "daily", force=True)

        assert first != second
        assert first.startswith("2024-20261202-101500")
        assert second.startswith("2024-20261202-101500")

    def test_an_id_already_on_disk_is_not_handed_out(self, service, monkeypatch):
        monkeypatch.setattr(services, "datetime", _FrozenDatetime)
        taken = service._new_run_id(2024)
        (service.runs_dir / taken).mkdir(parents=True)

        ids = {service._new_run_id(2024) for _ in range(50)}

        assert taken not in ids

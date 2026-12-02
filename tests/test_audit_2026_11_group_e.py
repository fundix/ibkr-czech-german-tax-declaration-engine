# tests/test_audit_2026_11_group_e.py
"""
Audit 2026-11, group E: the local GUI's own safety, and small fixes.

* W03 — a failed Flex request raised a requests error that quoted the URL,
  and with it the Flex token, into the job status, the log and the page.
* W22 — the local GUI checked neither Host nor Origin: any page open in the
  browser could POST to 127.0.0.1:8321 (overwrite statements, delete a year).
* W23 — an upload replaced the slot's file in place, unchecked and without
  a copy; one wrong file destroyed the statement before it.
* E01 — the net-worth series took the newest 365 rows of ALL years before
  filtering by year, so a running year pushed a closed year's points out.
* E02 — tests wrote into the real cache/user_classifications.json.
* E03 — with ČNB down, every conversion asked again for the same day.
* E06 — /ibkr/fetch accepted a year that has not begun.

All figures are synthetic.
"""
from datetime import date

import pytest
import requests

pytest.importorskip("fastapi")  # the web extra: skipped, not a collection error

from fastapi.testclient import TestClient  # noqa: E402

import src.config as config  # noqa: E402
from src.utils.cnb_exchange_rate_provider import CNBExchangeRateProvider  # noqa: E402
from src.webapp import ibkr_flex  # noqa: E402
from src.webapp.app import create_app  # noqa: E402
from src.webapp.ibkr_flex import FlexFetchError  # noqa: E402
from src.webapp.services import RunService, VALUATION_FORMULA_VERSION  # noqa: E402

TRADES_HEADER = b"CurrencyPrimary,AssetClass,Symbol,Description,TradeDate,Quantity,TradePrice\n"
TRADES = TRADES_HEADER + b"USD,STK,SYNA,SYNTHETIC ALPHA INC,2025-01-15,10,10\n"


@pytest.fixture
def service(tmp_path):
    svc = RunService(data_dir=tmp_path / "data", runs_dir=tmp_path / "runs")
    yield svc
    svc.runner.shutdown(wait=False)


# ---------------------------------------------------------------------------
# W03 — no token in a Flex error
# ---------------------------------------------------------------------------

class TestW03TokenStaysOutOfErrors:
    def test_a_failed_request_names_no_url(self, monkeypatch):
        secret = "SECRET-FLEX-TOKEN-123"

        def failing_get(url, params=None, **kwargs):
            response = requests.Response()
            response.status_code = 503
            raise requests.HTTPError(
                f"503 Server Error for url: {url}?t={params['t']}&q=1", response=response)

        monkeypatch.setattr(ibkr_flex.requests, "get", failing_get)

        with pytest.raises(FlexFetchError) as info:
            ibkr_flex._http_get("https://example.invalid/SendRequest", {"t": secret, "q": "1"})

        assert secret not in str(info.value)
        assert "HTTP 503" in str(info.value)
        # Not chained: a logged traceback would show the original message.
        assert info.value.__cause__ is None and info.value.__suppress_context__


# ---------------------------------------------------------------------------
# W22 — Host and Origin
# ---------------------------------------------------------------------------

class TestW22LocalOnly:
    @pytest.fixture
    def client(self, service):
        with TestClient(create_app(services=service),
                        base_url="http://127.0.0.1:8321") as c:
            yield c

    def test_a_foreign_host_is_refused(self, client):
        response = client.get("/files", headers={"host": "attacker.example:8321"})

        assert response.status_code == 400

    def test_a_post_from_a_foreign_page_is_refused(self, client):
        response = client.post("/files/upload", data={"tax_year": "2025"},
                               headers={"origin": "https://attacker.example"},
                               follow_redirects=False)

        assert response.status_code == 403

    def test_a_null_origin_is_refused(self, client):
        response = client.post("/files/upload", data={"tax_year": "2025"},
                               headers={"origin": "null"}, follow_redirects=False)

        assert response.status_code == 403

    def test_the_gui_itself_may_post(self, client):
        response = client.post("/files/upload", data={"tax_year": "2025"},
                               headers={"origin": "http://127.0.0.1:8321"},
                               follow_redirects=False)

        assert response.status_code == 303

    def test_a_request_without_origin_still_works(self, client):
        # curl, scripts, MCP: no browser, no Origin.
        response = client.post("/files/upload", data={"tax_year": "2025"},
                               follow_redirects=False)

        assert response.status_code == 303

    def test_a_server_bound_to_every_interface_skips_the_host_check(self, service):
        with TestClient(create_app(services=service, bind_host="0.0.0.0"),
                        base_url="http://192.168.1.20:8321") as c:
            assert c.get("/files").status_code == 200
            # ...but not the Origin check.
            assert c.post("/files/upload", data={"tax_year": "2025"},
                          headers={"origin": "https://attacker.example"},
                          follow_redirects=False).status_code == 403


# ---------------------------------------------------------------------------
# W23 — an upload is checked, and the file it replaces is kept
# ---------------------------------------------------------------------------

class TestW23Uploads:
    def test_a_file_of_another_kind_is_refused_and_the_old_one_stays(self, service):
        service.save_upload(2025, "trades", TRADES)

        with pytest.raises(ValueError, match="chybí sloupce"):
            service.save_upload(2025, "cash", TRADES)          # trades as cash
        with pytest.raises(ValueError, match="není CSV"):
            service.save_upload(2025, "trades", b"<html><body>Error</body></html>")

        assert (service.data_dir / "2025" / "trades.csv").read_bytes() == TRADES

    def test_the_replaced_file_is_kept(self, service):
        service.save_upload(2025, "trades", TRADES)
        newer = TRADES + b"USD,STK,SYNA,SYNTHETIC ALPHA INC,2025-02-15,5,11\n"

        service.save_upload(2025, "trades", newer)

        (backup,) = list((service.data_dir / "2025").glob("trades.csv.*.bak"))
        assert backup.read_bytes() == TRADES
        assert (service.data_dir / "2025" / "trades.csv").read_bytes() == newer

    def test_the_files_page_says_what_was_refused(self, service):
        with TestClient(create_app(services=service)) as client:
            response = client.post(
                "/files/upload", data={"tax_year": "2025"},
                files={"cash": ("cash.csv", TRADES, "text/csv")})

        assert response.status_code == 200
        assert "Neuloženo" in response.text and "cash.csv" in response.text


# ---------------------------------------------------------------------------
# E01 — the year filtered before the limit
# ---------------------------------------------------------------------------

class TestE01SeriesPerYear:
    def test_a_running_year_does_not_push_out_a_closed_years_points(self, service):
        rows = [(f"2025-12-0{d}T10:00:00", 2025, f"{d}00", VALUATION_FORMULA_VERSION)
                for d in (1, 2, 3)]
        rows += [(f"2026-01-0{d}T10:00:00", 2026, f"{d}000", VALUATION_FORMULA_VERSION)
                 for d in (1, 2, 3, 4, 5)]
        with service._snapshot_db() as conn:
            conn.executemany(
                "INSERT INTO snapshots (taken_at, tax_year, total_value_czk,"
                " formula_version) VALUES (?, ?, ?, ?)", rows)

        series = service.snapshot_series(2025, limit=3)

        assert [p["total_value_czk"] for p in series["points"]] == ["100", "200", "300"]
        assert series["excluded_other_years"] == 5


# ---------------------------------------------------------------------------
# E02, E03, E06
# ---------------------------------------------------------------------------

class TestE02ClassificationCache:
    def test_tests_do_not_write_the_real_cache(self):
        assert "cache/user_classifications.json" not in str(
            config.CLASSIFICATION_CACHE_FILE_PATH).replace("\\", "/")


class _Down(CNBExchangeRateProvider):
    """ČNB not answering at all."""

    def __init__(self, *args, **kwargs):
        self.asked = []
        super().__init__(*args, **kwargs)

    def _fetch_rates_for_date(self, query_date):
        self.asked.append(query_date)
        return None


class TestE03FailedDayIsNotAskedAgain:
    def test_one_request_per_day_while_cnb_is_down(self, tmp_path):
        provider = _Down(cache_file_path=str(tmp_path / "cnb.json"))
        provider.max_fallback_days = 0
        day = date(2024, 3, 5)

        assert provider.get_rate_info(day, "USD") is None
        assert provider.get_rate_info(day, "USD") is None
        assert provider.get_rate_info(day, "EUR") is None

        assert provider.asked == [day]

    def test_it_is_asked_again_after_a_while(self, tmp_path):
        provider = _Down(cache_file_path=str(tmp_path / "cnb.json"))
        provider.max_fallback_days = 0
        provider.get_rate_info(date(2024, 3, 5), "USD")
        for key in provider._failed_fetches:
            provider._failed_fetches[key] -= provider.FAILED_FETCH_RETRY_S + 1

        provider.get_rate_info(date(2024, 3, 5), "USD")

        assert len(provider.asked) == 2


class TestE06FutureYear:
    def test_a_year_that_has_not_begun_is_refused(self, service):
        with pytest.raises(ValueError, match="ještě nezačal"):
            service.start_fetch_and_run(date.today().year + 1)

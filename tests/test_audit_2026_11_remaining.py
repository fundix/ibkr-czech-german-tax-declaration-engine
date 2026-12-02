# tests/test_audit_2026_11_remaining.py
"""
Audit 2026-11, the remaining small findings.

* W09 — a run handed back by the compute cache did not become the newest,
  so tools without a run_id read a later what-if run instead.
* E04 — downloaded exports carried none of the warnings the app learns about
  a run after it was computed.
* E05 — MCP list_datasets returned the newest ten runs only, while the
  server's instructions send an agent there for an older run's id.
* W10 — the "Daň?" panel of an unpinned sell rung could price a lot that a
  pinned rung reserves.
* W12 — a pasted target name matched a description prefix inside a word
  ("ap" → "APPLE INC"), skipping the similarity thresholds.

All figures are synthetic.
"""
import json
from decimal import Decimal

import pytest

pytest.importorskip("fastapi")  # the web extra: skipped, not a collection error

from fastapi.testclient import TestClient  # noqa: E402

from src.webapp.app import create_app  # noqa: E402
from tests.support.golden_fx import GoldenCnbProvider, GoldenEcbProvider
from tests.test_audit_2026_11_fixes import _seed_synthetic_year, service  # noqa: F401
from tests.test_mcp_server import _call, _payload, server  # noqa: F401
from tests.test_webapp_services import _result_with_proceeds, _sim_position
from tests.test_webapp_services import stub_service  # noqa: F401


def _run(svc, run_id, method="fifo"):
    return svc._execute_run(run_id, 2024, "daily", ecb_provider=GoldenEcbProvider(),
                            cz_fx_provider=GoldenCnbProvider(), pairing_method=method)


# ---------------------------------------------------------------------------
# W09 — a reused run becomes the newest
# ---------------------------------------------------------------------------

class TestW09ReusedRunIsTheNewest:
    def test_a_cache_hit_moves_the_run_to_the_top(self, service):
        _seed_synthetic_year(service)
        _run(service, "2024-a-first")          # settles the classifications
        _run(service, "2024-b-fifo")
        _run(service, "2024-c-lifo-what-if", method="lifo")
        assert service.latest_run_id(2024) == "2024-c-lifo-what-if"

        job_id, run_id = service.start_run(2024, "daily", "fifo")

        assert job_id is None and run_id == "2024-b-fifo"     # from the cache
        assert service.latest_run_id(2024) == "2024-b-fifo"
        assert service.get_run("2024-b-fifo").get("last_used_at")


# ---------------------------------------------------------------------------
# E04 — downloads say what the app knows about the run
# ---------------------------------------------------------------------------

class TestE04DownloadsCarryTheWarnings:
    def _flagged_run(self, svc):
        _seed_synthetic_year(svc)
        _run(svc, "2024-dl")
        meta_path = svc.runs_dir / "2024-dl" / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["fingerprint_version"] = "v1"            # computed by an older version
        meta["notes"] = ["Synthetic note about this run."]
        meta_path.write_text(json.dumps(meta), encoding="utf-8")

    def test_the_file_name_and_the_json_say_so(self, service):
        self._flagged_run(service)

        with TestClient(create_app(services=service)) as client:
            response = client.get("/results/2024-dl/download/daily.json")
            pdf = client.get("/results/2024-dl/download/daily.pdf")

        assert response.status_code == 200
        assert "UPOZORNENI" in response.headers["content-disposition"]
        assert "Synthetic note about this run." in response.json()["run_notes"]
        assert "UPOZORNENI" in pdf.headers["content-disposition"]


# ---------------------------------------------------------------------------
# E05 — MCP list_datasets per year
# ---------------------------------------------------------------------------

class TestE05ListDatasetsPerYear:
    def test_a_years_runs_are_listed(self, server):
        payload = _payload(_call(server, "list_datasets", {"tax_year": 2024, "limit": 1}))

        (run,) = payload["runs"]
        assert run["tax_year"] == 2024

    def test_a_year_without_runs_lists_none(self, server):
        payload = _payload(_call(server, "list_datasets", {"tax_year": 2019}))

        assert payload["runs"] == []


# ---------------------------------------------------------------------------
# W10 — lots reserved by pinned rungs
# ---------------------------------------------------------------------------

class TestW10ReservedLots:
    def test_a_reserved_lot_is_not_sold(self, stub_service):
        # Lot A (2020-01-10, 10 shares) is pinned to another rung.
        sim = stub_service._compute_simulation(
            _sim_position(), Decimal("30"), Decimal("12"), _result_with_proceeds(),
            reserved_by_date={"2020-01-10": Decimal("10")})

        assert [c["acquisition_date"] for c in sim["consumed"]] == ["2025-06-01"]
        assert sim["quantity"] == Decimal("20")
        assert sim["available"] == Decimal("20")

    def test_a_part_reservation_leaves_the_rest(self, stub_service):
        sim = stub_service._compute_simulation(
            _sim_position(), Decimal("5"), Decimal("12"), _result_with_proceeds(),
            reserved_by_date={"2020-01-10": Decimal("6")})

        consumed = sim["consumed"][0]
        assert consumed["acquisition_date"] == "2020-01-10"
        assert consumed["quantity"] == Decimal("4")


# ---------------------------------------------------------------------------
# W12 — a prefix only at a word boundary
# ---------------------------------------------------------------------------

class TestW12TargetNamePrefix:
    POSITIONS = [{"symbol": "AAPL", "description": "APPLE INC"},
                 {"symbol": "SYNA", "description": "SYNTHETIC ALPHA INC"}]

    def test_a_fragment_inside_a_word_is_no_prefix(self, stub_service):
        out = stub_service.resolve_target_symbol("Ap", self.POSITIONS)

        assert out["how"] != "částečný název"

    def test_a_whole_word_prefix_still_matches(self, stub_service):
        out = stub_service.resolve_target_symbol("Apple", self.POSITIONS)

        assert out["symbol"] == "AAPL" and out["how"] == "částečný název"


# ---------------------------------------------------------------------------
# Review of group D: LIFO with a skip, options always FIFO
# ---------------------------------------------------------------------------

def _three_lots():
    pos = _sim_position()
    pos["quantity_long"] = "30"
    pos["lots"] = [
        {"acquisition_date": "2019-01-10", "quantity": "10", "unit_cost_eur": "8",
         "acquisition_estimated": False, "time_test_deadline": "2022-01-10"},
        {"acquisition_date": "2024-06-01", "quantity": "10", "unit_cost_eur": "10",
         "acquisition_estimated": False, "time_test_deadline": "2027-06-01"},
        {"acquisition_date": "2025-06-01", "quantity": "10", "unit_cost_eur": "10",
         "acquisition_estimated": False, "time_test_deadline": "2028-06-01"},
    ]
    return pos


class TestLifoLadder:
    def test_each_rung_takes_the_next_newest_lot(self, stub_service):
        dates = []
        for skip in ("0", "10", "20"):
            sim = stub_service._compute_simulation(
                _three_lots(), Decimal("10"), Decimal("12"), _result_with_proceeds(),
                Decimal(skip), None, "lifo")
            dates.append(sim["consumed"][0]["acquisition_date"])

        assert dates == ["2025-06-01", "2024-06-01", "2019-01-10"]

    def test_a_pinned_rung_still_sells_its_own_lot(self, stub_service):
        # Pinned to 2024-06-01: the 10 shares acquired before it are skipped.
        sim = stub_service._compute_simulation(
            _three_lots(), Decimal("10"), Decimal("12"), _result_with_proceeds(),
            Decimal("10"), None, "lifo", skip_order="acquired_before")

        assert [c["acquisition_date"] for c in sim["consumed"]] == ["2024-06-01"]

    def test_options_are_paired_fifo_whatever_the_run(self, stub_service):
        pos = _three_lots()
        pos["category"] = "OPTION"
        pos["multiplier"] = "100"

        sim = stub_service._compute_simulation(
            pos, Decimal("10"), Decimal("12"), _result_with_proceeds(),
            Decimal(0), None, "lifo")

        assert sim["consumed"][0]["acquisition_date"] == "2019-01-10"
        assert sim["pairing_method"] == "fifo"



# ---------------------------------------------------------------------------
# Review of group E: Origin with its port, framing, binds, Flex answers
# ---------------------------------------------------------------------------

import pytest  # noqa: E402

from src.webapp.ibkr_flex import FlexFetchError  # noqa: E402


def _client(svc, base_url="http://127.0.0.1:8321", bind_host=None):
    return TestClient(create_app(services=svc, bind_host=bind_host), base_url=base_url)


class TestLocalOnlyTightened:
    def test_a_page_on_another_local_port_is_another_origin(self, service):
        with _client(service) as c:
            for origin in ("http://localhost:3000", "http://127.0.0.1:9999",
                           "https://localhost"):
                response = c.post("/files/upload", data={"tax_year": "2025"},
                                  headers={"origin": origin}, follow_redirects=False)
                assert response.status_code == 403, origin

    def test_no_page_may_frame_the_gui(self, service):
        with _client(service) as c:
            response = c.get("/files")

        assert response.headers["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]

    def test_bound_to_every_interface_a_dns_name_is_still_refused(self, service):
        with _client(service, "http://attacker.example:8321", "0.0.0.0") as c:
            assert c.get("/files").status_code == 400
        with _client(service, "http://192.168.1.20:8321", "0.0.0.0") as c:
            assert c.get("/files").status_code == 200

    def test_an_ipv6_bind_is_answered_in_brackets(self, service):
        with _client(service, bind_host="fe80::1") as c:
            assert c.get("/files", headers={"host": "[fe80::1]:8321"}).status_code == 200

    def test_the_runs_page_fetches_on_load_only_for_the_users_own_visit(
            self, service, monkeypatch):
        monkeypatch.setattr(service, "should_auto_fetch", lambda year: True)
        service.flex_config_path.parent.mkdir(parents=True, exist_ok=True)
        service.flex_config_path.write_text(json.dumps({   # synthetic, never used
            "token": "synthetic-token",
            "queries": {"trades": "1", "cash": "2", "positions": "3"},
        }), encoding="utf-8")
        with _client(service) as c:
            own = c.get("/runs", headers={"sec-fetch-site": "none"}).text
            foreign = c.get("/runs", headers={"sec-fetch-site": "cross-site"}).text

        trigger = 'hx-post="/ibkr/fetch" hx-trigger="load"'
        assert trigger in own
        assert trigger not in foreign


class TestFlexAnswersChecked:
    def test_an_xml_positions_answer_does_not_replace_the_positions(self, service):
        year_dir = service.data_dir / "2026"
        year_dir.mkdir(parents=True)
        positions = year_dir / "positions_end.csv"
        positions.write_bytes(b"Symbol,Quantity\nSYNA,10\n")

        with pytest.raises(FlexFetchError, match="něco jiného než výpis"):
            service._download_positions(
                2026, "token", "1",
                fetch=lambda *a, **k: b"<FlexQueryResponse>...</FlexQueryResponse>")

        assert positions.read_bytes() == b"Symbol,Quantity\nSYNA,10\n"

"""Layout Hera: gas e luce nello stesso PDF (estratto di prova con valori inventati)."""
import io
from pathlib import Path

import pytest

from app import db
from app.services import extraction
from test_public import make, seed_catalog, upload as simulate

TEXT = (Path(__file__).parent / "fixtures" / "bill_hera.txt").read_text()


def sections():
    return {read(s)["commodity"]: s for s in extraction.split_services(TEXT)}


def read(text):
    return extraction.read_fields(text)[0]


def offer(text, commodity):
    return extraction.offer_terms(text, commodity)


def test_combined_pdf_is_split_by_service():
    assert list(sections()) == ["gas", "power"]
    assert extraction.split_services("altro fornitore") == ["altro fornitore"]


def test_power_section_is_read_completely():
    f, used = extraction.read_fields(sections()["power"])
    assert set(extraction.REQUIRED) <= set(f) and used == ["Hera Comm"] and f["supplier"] == "Hera Comm"
    assert (f["period_start"], f["period_end"]) == ("2026-03-01", "2026-04-30")
    assert (f["consumption"], f["total_eur"], f["reading_type"]) == (200.0, 70.0, "effettiva")
    assert (f["kwh_f1"], f["kwh_f2"], f["kwh_f3"]) == (60.0, 55.0, 85.0)
    assert (f["power_kw"], f["power_rate_kw_month"]) == (3.0, 2.0)
    assert (f["max_power_kw"], f["annual_max_power_kw"]) == (1.25, 3.1)
    assert (f["annual_consumption"], f["annual_spend"]) == (1200.0, 480.5)


def test_bands_not_matching_the_readings_are_left_out():
    broken = sections()["power"].replace("Fascia F2 2.000,000 2.030,000", "Fascia F2 2.000,000 2.090,000")
    f = read(broken)
    assert f["consumption"] == 200.0 and not {"kwh_f1", "kwh_f2", "kwh_f3"} & set(f)


def test_incomplete_peak_history_is_left_out():
    f = read(sections()["power"].replace("1,25\nkW\n", ""))
    assert "max_power_kw" not in f and "annual_max_power_kw" not in f


def test_gas_section_is_read_completely():
    f = read(sections()["gas"])
    assert set(extraction.REQUIRED) <= set(f)
    assert (f["consumption"], f["total_eur"], f["reading_type"]) == (40.74688, 51.5, "stimata")
    assert (f["coeff_c"], f["mc"], f["annual_consumption"], f["annual_spend"]) == (1.018672, 40.0, 600.0, 700.0)


def test_power_offer_reproduces_the_billed_formula():
    t = offer(TEXT, "power")
    o = t.offer
    assert (o["supplier"], o["name"]) == ("Hera Comm", "Casa Prova Luce - V1")
    assert (o["price_type"], o["expires_on"]) == ("indexed", "2027-11-30")
    # prezzo netto del risparmio = PUN + spread, senza maggiorazione per perdite
    assert o["spread"] == pytest.approx(0.33 * 0.030 + 0.67 * 0.030) and o["loss_pct"] == 0
    assert (o["dispatching"], o["capacity"], o["fixed_fee_month"]) == (pytest.approx(0.029), 0.005, 4.0)
    assert t.pun == pytest.approx(0.33 * 0.11 + 0.67 * 0.12) and not t.approximate


def test_power_offer_unrecognised_when_spread_is_not_constant():
    assert offer(TEXT.replace("0,1000000 01.03.2026", "0,0800000 01.03.2026"), "power") is None


def test_gas_offer_is_a_flagged_fixed_price_at_the_last_applied_price():
    t = offer(TEXT, "gas")
    o = t.offer
    assert (o["price_type"], o["price"], o["fixed_fee_month"]) == ("fixed", 0.7, 5.0)
    assert o["name"] == "Casa Prova Gas - V1 (prezzo fisso stimato)" and t.approximate


@pytest.fixture
def hera_pdf(monkeypatch):
    monkeypatch.setattr(extraction, "pdf_text", lambda p: TEXT)


def post_pdf(client):
    return client.post("/api/bills/upload", data={"commodity": "power", "pdf": (io.BytesIO(b"%PDF"), "hera.pdf")},
                       content_type="multipart/form-data").json


def test_one_combined_pdf_saves_both_bills_with_separate_files(client, hera_pdf):
    bulk = post_pdf(client)["bulk"]
    assert bulk["imported"] == 2 and "Importate 2 bollette su 2" in bulk["messages"][0]["text"]
    approx = [m for m in bulk["messages"] if "inserisci" in m["text"].lower()]
    assert approx and approx[0]["level"] == "warn"
    with client.application.app_context():
        paths = {b.pdf_path for b in db.list_bills()}
    assert len(paths) == 2  # cancellare una bolletta non toglie il PDF all'altra
    assert any("registrata a prezzo fisso" in a["text"] for a in client.get("/api/home").json["alerts"])
    again = post_pdf(client)["bulk"]
    assert again["imported"] == 0 and sum("già presente" in m["text"] for m in again["messages"]) == 2


def test_simulation_returns_one_result_per_service(tmp_path, hera_pdf):
    app = make(tmp_path)
    seed_catalog(app)
    r = simulate(app.test_client())
    assert r.status_code == 200, r.json
    gas, power = r.json["results"]
    assert (gas["commodity"], power["commodity"]) == ("gas", "power")
    assert any("prezzo fisso" in m["text"] for m in gas["messages"]) and not power["messages"]

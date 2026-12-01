import dataclasses
import io
import uuid
from flask import current_app, jsonify, request, send_file
from pypdf.errors import PyPdfError

from .. import auth, db, forms
from ..models import COMMODITIES, UNIT, Bill, Offer
from ..services import extraction
from ..services.history import chart_data, history
from ..services.paging import paginate
from . import ApiError, bp, dump, msg, storage
from .compare import page_info

PER_PAGE = 25


def _save_pdf(data: bytes) -> str:
    """Salva il PDF nello storage (cartella o S3) e ne restituisce il nome."""
    name = f"{uuid.uuid4().hex}.pdf"
    storage().put(name, data)
    return name


def _has_manual_current(commodity: str) -> bool:
    """L'offerta attuale si ricava dalla bolletta solo se non ne hai già una inserita a mano."""
    return any(o.is_current and not (o.source or "").startswith("bolletta:") for o in db.list_offers(commodity))


def _detect_current_offer(bill_id: int, bills: list[Bill]) -> dict:
    """Crea/aggiorna l'offerta attuale dal PDF della bolletta e riallinea PUN/PSV al mese in bolletta."""
    bill = next(b for b in bills if b.id == bill_id)
    text = extraction.pdf_text(storage().get(bill.pdf_path))
    terms = extraction.offer_terms(text, bill.commodity, db.list_layouts())
    if terms is None:
        return msg("info", "Offerta attuale non riconosciuta nella bolletta: "
                   "inseriscila a mano in Offerte per vedere il risparmio.")
    db.save_detected_offer(Offer(**terms.offer, is_current=True, source=f"bolletta:{bill_id}"))
    message = f"Offerta attuale rilevata dalla bolletta: «{terms.offer['name']}»."
    level = "info"
    if terms.approximate:
        level = "warn"
        message += (" È a prezzo variabile ma la bolletta non riporta l'indice: "
                    "l'ho registrata a prezzo fisso, all'ultimo prezzo applicato."
                    " Per stime più accurate inserisci l'offerta a mano (Offerte, nuova offerta marcata «attuale»).")
    latest = max(b.period_end for b in bills)
    key, value = ("pun", terms.pun) if terms.pun else ("psv", terms.psv)
    settings = db.get_settings()
    adopted_recent = settings.get(key + "_recent") == settings[key]  # l'utente ha scelto i prezzi recenti: non toccarli
    if bill.period_end >= latest and value and not adopted_recent and auth.is_admin():  # PUN/PSV sono globali: non li cambia chi carica una bolletta
        factor = db.get_index_factors()[key][int(bill.period_end[5:7]) - 1]  # il mese in bolletta non è un mese medio
        db.save_settings({key: round(value / factor, 6)})
        message += f" {key.upper()} medio annuo assunto: {value / factor:.4f} ({value:.4f} del mese ÷ {factor:.2f} stagionalità)."
    return msg(level, message)


def strs(data: dict) -> dict:
    """Valori JSON -> stringhe come in un form HTML, così `forms.parse` resta l'unico parser."""
    return {k: ("on" if v is True else "" if v in (None, False) else str(v)) for k, v in data.items()}


@bp.get("/bills")
def list_bills():
    page = paginate(db.list_bills(), request.args.get("page", 1, type=int), PER_PAGE)
    return jsonify(items=dump(page.items), page=page_info(page))


@bp.post("/bills")
def create_bill():
    try:
        bill = forms.parse(Bill, strs(request.get_json(silent=True) or {})).with_derived_consumption()
    except ValueError as e:
        raise ApiError(str(e)) from None
    bill_id = db.add_bill(bill)
    messages = [msg("info", "Bolletta salvata.")]
    if bill.pdf_path and not _has_manual_current(bill.commodity):
        messages.append(_detect_current_offer(bill_id, db.list_bills(bill.commodity)))
    return jsonify(id=bill_id, messages=messages), 201


@bp.delete("/bills/<int:id>")
def delete_bill(id: int):
    db.delete_bill(id)
    return jsonify(ok=True)


@bp.post("/bills/<int:id>/detect-offer")
def detect_offer(id: int):
    bills = db.list_bills()
    bill = next((b for b in bills if b.id == id and b.pdf_path), None) or ApiError("Bolletta non trovata.", 404)
    if isinstance(bill, ApiError):
        raise bill
    return jsonify(messages=[_detect_current_offer(id, [b for b in bills if b.commodity == bill.commodity])])


@bp.get("/bills/<int:id>/pdf")
def bill_pdf(id: int):
    bill = next((b for b in db.list_bills() if b.id == id and b.pdf_path), None)
    if bill is None:
        raise ApiError("Bolletta non trovata.", 404)
    try:
        return send_file(io.BytesIO(storage().get(bill.pdf_path)), mimetype="application/pdf")
    except FileNotFoundError:
        raise ApiError("PDF non trovato.", 404) from None


def prefill(name: str, pdf: bytes, commodity: str = "power") -> dict:
    """Valori del modulo bolletta letti dal PDF; se la lettura non basta indica il PDF da cui insegnare il layout."""
    values: dict = {"pdf_path": name, "commodity": commodity}
    messages, teach = [], None
    try:
        fields, method = extraction.extract_bill(pdf, layouts=db.list_layouts())
        values.update(fields)
        messages.append(msg("info", f"Dati letti con {method}: controllali prima di salvare."))
    except extraction.ExtractionError as e:
        values.update(e.partial)
        teach = None if isinstance(e, extraction.NoTextError) else name  # su un'immagine non c'è niente da insegnare
        messages.append(msg("warn", f"Lettura non riuscita ({e}): completa il modulo a mano."))
    return {"values": values, "teach_pdf": teach, "messages": messages}


@bp.post("/bills/upload")
def upload():
    """Un PDF di una fornitura: valori precompilati da confermare. Più PDF, o uno con luce e gas: import in blocco."""
    files = [(f.filename, f.read()) for f in request.files.getlist("pdf") if f.filename]
    if not files:
        raise ApiError("Seleziona un file PDF.")
    try:
        if len(files) == 1 and len(_services(files[0][1])) == 1:
            name = _save_pdf(files[0][1])
            return jsonify(prefill=prefill(name, files[0][1], request.form.get("commodity", "power")))
    except PyPdfError:
        raise ApiError("Il file non è un PDF valido.") from None
    return jsonify(bulk=_bulk_import(files))


def _services(pdf: bytes) -> list[str]:
    return extraction.split_services(extraction.pdf_text(pdf).strip(), db.list_layouts())


def _read_files(files) -> list[tuple[str, bytes, str | None, str | None]]:
    """(etichetta, PDF, testo di una fornitura, errore): una voce per ogni bolletta contenuta nei file."""
    entries = []
    for filename, pdf in files:
        try:
            texts = _services(pdf)
        except PyPdfError as e:
            entries.append((filename, pdf, None, str(e)))
            continue
        for n, text in enumerate(texts, 1):
            label = filename if len(texts) == 1 else f"{filename} (fornitura {n})"
            entries.append((label, pdf, text, None))
    return entries


def _bulk_import(files) -> dict:
    """Salva solo le bollette lette per intero e non già presenti; le altre vengono segnalate e scartate."""
    known = {(b.commodity, b.period_start, b.period_end) for b in db.list_bills()}
    latest: dict[str, int] = {}
    latest_end: dict[str, str] = {}
    problems = []
    layouts = db.list_layouts()
    entries = _read_files(files)
    for label, pdf, text, error in entries:
        if text is None:
            problems.append(f"{label}: {error}.")
            continue
        try:
            fields, _ = extraction.extract_text(text, layouts=layouts)
            bill = Bill(**fields).with_derived_consumption()
            key = (bill.commodity, bill.period_start, bill.period_end)
            if key in known:
                raise ValueError("già presente")
        except (extraction.ExtractionError, TypeError, ValueError) as e:
            hint = " Caricalo da solo per insegnare all'app a leggerlo." if isinstance(e, extraction.ExtractionError) and not isinstance(e, extraction.NoTextError) else ""
            problems.append(f"{label}: {e}.{hint}")
            continue
        known.add(key)
        # ogni bolletta ha la sua copia: eliminandone una, l'altra dello stesso PDF resta leggibile
        bill_id = db.add_bill(dataclasses.replace(bill, pdf_path=_save_pdf(pdf)))
        if bill.period_end >= latest_end.get(bill.commodity, ""):
            latest[bill.commodity], latest_end[bill.commodity] = bill_id, bill.period_end
    imported = len(entries) - len(problems)
    messages = [msg("info" if imported else "warn", f"Importate {imported} bollette su {len(entries)}.")]
    messages += [msg("warn", p) for p in problems]
    for commodity, bill_id in latest.items():
        if not _has_manual_current(commodity):
            messages.append(_detect_current_offer(bill_id, db.list_bills(commodity)))
    return {"imported": imported, "total": len(entries), "messages": messages}


@bp.get("/history/<commodity>")
def history_data(commodity: str):
    if commodity not in COMMODITIES:
        raise ApiError("Fornitura non valida.", 404)
    rows = history(db.list_bills(commodity))
    return jsonify(unit=UNIT[commodity], rows=dump(rows), chart=chart_data(rows))

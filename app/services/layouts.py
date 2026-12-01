"""Layout di lettura delle bollette come dati: regole «etichetta → valore».

Tutta la lettura a regole (gratuita e locale) è descritta da layout, applicati in quest'ordine:
1. layout *forniti con l'app*, uno per fornitore: file JSON in `app/layouts/` (stesso formato di quelli esportati);
2. layout *di riserva* (`fallback`), le etichette comuni a molte bollette, provati su qualsiasi fornitore;
3. layout *insegnati dall'utente* (tabella `bill_layouts`).
Nel codice non ci sono regole legate a un fornitore.

Una regola dice solo dove cercare: un testo-etichetta e se il valore lo segue o lo precede. Non contiene mai
valori della bolletta, per questo si può condividere (`report`) per farla diventare un layout fornito.
Formato JSON:  {"version": 1, "name": "...", "signature": "testo che identifica il fornitore", "rules": [...]}
Regola:        {"field": "total_eur", "kind": "number", "anchor": "Totale da pagare", "side": "before", "index": 0}
               {"field": "commodity", "kind": "keyword", "anchor": "ENERGIA ELETTRICA", "value": "power"}
Le opzioni avanzate (`sections`, `exclusive`, `offer`, serie e somme) sono descritte in `app/layouts/README.md`."""
from __future__ import annotations

import dataclasses
import json
import re
import typing
from dataclasses import dataclass, field
from pathlib import Path

from ..models import SYSTEM_FIELDS, Bill

VERSION = 1
MONTHS = {
    m: i for i, m in enumerate(
        "gennaio febbraio marzo aprile maggio giugno luglio agosto settembre ottobre novembre dicembre".split(), 1
    )
}
NUM = r"(\d{1,3}(?:\.\d{3})*(?:,\d+)?|\d+(?:,\d+)?)"  # numero all'italiana; nei `pattern` si scrive {num}
BUILTIN_DIR = Path(__file__).resolve().parent.parent / "layouts"
MAX_ANCHOR = 60  # un'etichetta più lunga è quasi certamente testo libero, non un'etichetta
WINDOW = 100  # caratteri in cui cercare il valore accanto all'etichetta
SERIES_GAP = 8  # caratteri al massimo tra due valori consecutivi di una serie (es. «1,50 kW 1,60 kW»)
BANDS_TOLERANCE = 0.5  # kWh di scarto ammesso tra la somma delle fasce e il consumo fatturato
PICKS = {"last": lambda v: v[-1], "max": max, "min": min}
NOT_TEACHABLE = SYSTEM_FIELDS | {"pdf_path"}

_MONTH = "|".join(MONTHS)
# i valori sono «token» isolati: "F1" o "2026-06" non contano come numeri dentro un'etichetta
_EDGE_L, _EDGE_R = r"(?<![\w.,/-])", r"(?![\w/])(?![.,]\d)"
VALUE_RE = {
    "number": re.compile(_EDGE_L + NUM + _EDGE_R),
    "date": re.compile(
        _EDGE_L + r"(?:(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})|(\d{1,2})\s+(" + _MONTH + r")\s+(\d{4}))" + _EDGE_R, re.I
    ),
}
# etichette sospette: sequenze lunghe di cifre, e-mail, codici tipo IBAN/POD/CF
_PERSONAL = re.compile(r"\d{3,}|@|\b[A-Z]{2}\d{2}[A-Z0-9]{8,}|\b[A-Z]{6}\d{2}[A-Z]\d{2}[A-Z]\d{3}[A-Z]\b|\bIT\d{3}[A-Z]\w{6,}", re.I)


def num(s: str) -> float:
    return float(s.replace(".", "").replace(",", "."))


def expand(pattern: str) -> str:
    return pattern.replace("{num}", NUM)


@dataclass(frozen=True)
class Rule:
    field: str
    kind: str  # number | date | keyword | text
    anchor: str = ""
    side: str = "before"  # il valore sta dopo (before) o prima (after) l'etichetta
    index: int = 0  # quale valore accanto all'etichetta (0 = il più vicino)
    value: str | None = None  # solo keyword: il valore del campo quando il testo compare
    unit: str | None = None  # numero seguito da questa unità, sulla riga dell'etichetta
    count: int | None = None  # serie di esattamente `count` valori dopo l'etichetta, ridotta con `pick`
    pick: str | None = None  # last | max | min (con `count`) oppure sum (su tutte le righe con l'etichetta)
    minus: int | None = None  # con `sum`: da ogni riga si prende valore[index] - valore[minus]

    pattern: str | None = None  # invece di `anchor`: regex con il valore nel gruppo (celle incollate)
    each: str | None = None  # con `pattern` e `count`: un valore della serie dentro il gruppo
    only: str | None = None  # la regola vale solo per questa fornitura (power | gas)
    title: bool = False  # testo in forma «Iniziali Maiuscole»

    def __post_init__(self):
        if not (self.anchor or self.pattern):
            raise ValueError("una regola richiede `anchor` o `pattern`")
        if self.pattern:
            try:
                re.compile(expand(self.pattern).replace("{value}", ""))
            except re.error as e:
                raise ValueError(f"`pattern` non valido: {e}") from None
        if self.pick not in (None, "sum", *PICKS) or (self.count is None) == (self.pick in PICKS):
            raise ValueError("`pick` last/max/min richiede `count`, e viceversa")

    def to_dict(self) -> dict:
        return {k: v for k, v in dataclasses.asdict(self).items() if v not in (None, False, "")}

    @classmethod
    def from_dict(cls, d: dict) -> Rule:
        known = {f.name for f in dataclasses.fields(cls)}
        return cls(**{"field": d["field"], "kind": d["kind"], **{k: v for k, v in d.items() if k in known}})


@dataclass
class Layout:
    name: str
    signature: str
    rules: list[Rule] = field(default_factory=list)
    id: int | None = None
    builtin: bool = False
    sections: str | None = None  # espressione regolare che apre la sezione di ogni fornitura (PDF con luce e gas)
    exclusive: bool = False  # il layout descrive tutta la bolletta: si saltano quelli di riserva
    offer: dict | None = None  # come ricavare l'offerta attuale (vedi `layout_offer`)
    fallback: bool = False  # layout di riserva: dopo quelli dei fornitori, escluso dai layout `exclusive`
    all_or_none: list[list[str]] = field(default_factory=list)  # campi validi solo se letti tutti insieme
    bands_tolerance: float | None = None  # scarto ammesso tra somma delle fasce e consumo (default BANDS_TOLERANCE)

    def matches(self, text: str) -> bool:
        if self.signature.casefold() not in text.casefold():
            return False
        return not self.sections or bool(re.search(self.sections, text, re.I))

    def split(self, text: str) -> list[str]:
        """Il testo di ogni fornitura; tutto il testo se il layout non ha sezioni."""
        starts = [m.start() for m in re.finditer(self.sections, text, re.I)] if self.sections else []
        return [text[a:b] for a, b in zip(starts, [*starts[1:], len(text)])] or [text]

    def to_json(self) -> str:
        extra = {"sections": self.sections, "exclusive": self.exclusive, "fallback": self.fallback,
                 "all_or_none": self.all_or_none, "bands_tolerance": self.bands_tolerance, "offer": self.offer}
        return json.dumps({"version": VERSION, "name": self.name, "signature": self.signature,
                           **{k: v for k, v in extra.items() if v},
                           "rules": [r.to_dict() for r in self.rules]}, ensure_ascii=False, indent=2)

    @classmethod
    def from_json(cls, raw: str, **extra) -> Layout:
        d = json.loads(raw)
        if d.get("version") != VERSION:
            raise ValueError("versione del layout non supportata")
        if sections := d.get("sections"):
            try:
                re.compile(sections)
            except re.error as e:
                raise ValueError(f"`sections` non valida: {e}") from None
        return cls(d["name"], d["signature"], [Rule.from_dict(r) for r in d["rules"]], sections=sections,
                   exclusive=bool(d.get("exclusive")), offer=d.get("offer"), fallback=bool(d.get("fallback")),
                   all_or_none=d.get("all_or_none", []), bands_tolerance=d.get("bands_tolerance"), **extra)


def builtin_layouts() -> list[Layout]:
    """Layout in `app/layouts/*.json`, quelli di riserva per ultimi.
    Un file non valido viene ignorato: non deve bloccare la lettura delle bollette."""
    out = []
    for path in sorted(BUILTIN_DIR.glob("*.json")):
        try:
            out.append(Layout.from_json(path.read_text(encoding="utf-8"), builtin=True))
        except (ValueError, KeyError, TypeError):
            continue
    return sorted(out, key=lambda x: x.fallback)


# --- campi insegnabili -------------------------------------------------------------------------

def teachable_fields() -> dict[str, str]:
    """Campo di `Bill` → tipo di regola. Deriva dai type hint, quindi un campo nuovo è insegnabile senza altro codice."""
    hints = typing.get_type_hints(Bill)
    kinds = {}
    for f in dataclasses.fields(Bill):
        if f.name in NOT_TEACHABLE:
            continue
        if f.metadata.get("choices"):
            kinds[f.name] = "keyword"
        elif f.name.endswith(("_on", "_start", "_end")):
            kinds[f.name] = "date"
        elif float in typing.get_args(hints[f.name]):
            kinds[f.name] = "number"
        else:
            kinds[f.name] = "text"
    return kinds


def choices(field_name: str) -> tuple[str, ...]:
    f = next(f for f in dataclasses.fields(Bill) if f.name == field_name)
    return tuple(f.metadata.get("choices", ()))


# --- applicare le regole -----------------------------------------------------------------------

def _anchor_re(anchor: str) -> re.Pattern:
    return re.compile(r"\s+".join(re.escape(t) for t in anchor.split()), re.I)


def _convert(kind: str, m: re.Match) -> str | float | None:
    if kind == "number":
        return num(m.group(1))
    g = m.groups()
    if g[0]:
        return _iso(int(g[0]), int(g[1]), int(g[2]))
    return _iso(int(g[3]), MONTHS[g[4].lower()], int(g[5]))


def _iso(day: int, month: int | None, year: int) -> str | None:
    return f"{year}-{month:02d}-{day:02d}" if month and 1 <= day <= 31 and 1 <= month <= 12 else None


def _line_after(text: str, end: int) -> str:
    return text[end:].split("\n", 1)[0]


def _before_unit(rule: Rule, text: str) -> float | None:
    """Il primo numero seguito da `rule.unit` su una riga che contiene l'etichetta."""
    pattern = re.compile(_EDGE_L + NUM + r"\s*" + re.escape(rule.unit) + r"(?![\w/])")
    for anchor in _anchor_re(rule.anchor).finditer(text):
        if m := pattern.search(_line_after(text, anchor.end())):
            return num(m.group(1))
    return None


def _series(rule: Rule, text: str, start: int) -> float | None:
    """Valori consecutivi dopo l'etichetta: devono essere esattamente `count`."""
    values, end = [], start
    for m in VALUE_RE["number"].finditer(text, start):
        if m.start() - end > SERIES_GAP:
            break
        values.append(num(m.group(1)))
        end = m.end()
    return PICKS[rule.pick](values) if len(values) == rule.count else None


def _line_sum(rule: Rule, text: str) -> float | None:
    """Somma, su tutte le righe con l'etichetta, del valore scelto (o della differenza tra due valori)."""
    needed = max(rule.index, rule.minus or 0)
    terms = []
    for anchor in _anchor_re(rule.anchor).finditer(text):
        found = [num(m.group(1)) for m in VALUE_RE["number"].finditer(_line_after(text, anchor.end()))]
        if needed < len(found):
            terms.append(found[rule.index] - (0 if rule.minus is None else found[rule.minus]))
    return round(sum(terms), 3) if terms else None


def _from_pattern(rule: Rule, text: str) -> str | float | None:
    """Gruppi: uno (numero, testo, segmento di una serie) o tre per le date (giorno, mese, anche a parole, anno)."""
    m = re.search(expand(rule.pattern), text, re.I)
    if not m:
        return None
    if rule.count:
        values = [num(v) for v in re.findall(rule.each or NUM, m.group(1))]
        return PICKS[rule.pick](values) if len(values) == rule.count else None
    if rule.kind == "keyword":
        return rule.value
    if rule.kind == "number":
        return num(m.group(1))
    if rule.kind == "date":
        day, month, year = m.groups()
        month = int(month) if month.isdigit() else MONTHS.get(month.lower())
        return _iso(int(day), month, int(year))
    value = m.group(1).strip()
    return value.title() if rule.title else value


def apply_rule(rule: Rule, text: str) -> str | float | None:
    if rule.pattern:
        return _from_pattern(rule, text)
    if rule.unit:
        return _before_unit(rule, text)
    if rule.pick == "sum":
        return _line_sum(rule, text)
    anchor = _anchor_re(rule.anchor).search(text)
    if not anchor:
        return None
    if rule.kind == "keyword":
        return rule.value
    if rule.kind == "text":  # il resto della riga dopo l'etichetta, senza puntini di riempimento
        rest = re.sub(r"\.{2,}\s*$", "", _line_after(text, anchor.end())).strip(" :")
        return rest or None
    if rule.count:
        return _series(rule, text, anchor.end())
    pattern = VALUE_RE[rule.kind]
    if rule.side == "before":
        found = list(pattern.finditer(text[anchor.end(): anchor.end() + WINDOW]))
    else:
        found = list(pattern.finditer(text[max(0, anchor.start() - WINDOW): anchor.start()]))[::-1]
    return _convert(rule.kind, found[rule.index]) if rule.index < len(found) else None


def _read_with(layout: Layout, text: str, already: dict) -> dict:
    """I campi che il layout aggiunge a quelli già letti, dopo i controlli di coerenza."""
    seen, added = dict(already), {}
    for rule in layout.rules:
        if rule.field in seen or (rule.only and seen.get("commodity") != rule.only):
            continue
        value = apply_rule(rule, text)
        if value is not None:
            seen[rule.field] = added[rule.field] = value
    for group in layout.all_or_none:
        if not all(name in seen for name in group):
            for name in group:
                added.pop(name, None)
    # fasce che non tornano con il consumo: si scartano
    merged = {**already, **added}
    bands = ("kwh_f1", "kwh_f2", "kwh_f3")
    tolerance = BANDS_TOLERANCE if layout.bands_tolerance is None else layout.bands_tolerance
    if all(k in merged for k in (*bands, "consumption")):
        if abs(sum(merged[k] for k in bands) - merged["consumption"]) > tolerance:
            for name in bands:
                added.pop(name, None)
    return added


def apply_layouts(text: str, fields: dict, layouts: list[Layout]) -> tuple[dict, list[str]]:
    """Completa `fields` con i layout il cui fornitore compare nel testo; non sovrascrive mai un campo già letto.
    Restituisce (campi, nomi dei layout usati)."""
    out, used = dict(fields), []
    for layout in layouts:
        if not layout.matches(text):
            continue
        if added := _read_with(layout, text, out):
            out |= added
            used.append(layout.name)
    if out.get("period_start") and out.get("period_end") and out["period_start"] > out["period_end"]:
        out.pop("period_start"), out.pop("period_end")  # date incoerenti: meglio chiederle che salvarle sbagliate
    return out, used


# --- imparare una regola da un esempio ---------------------------------------------------------

def _values_free(segment: str, kind: str) -> tuple[str, int]:
    """Taglia il segmento al primo valore (numero/data) e dice quanti valori seguono: l'etichetta non deve contenerne."""
    pattern = VALUE_RE.get(kind, VALUE_RE["number"])
    found = list(pattern.finditer(segment))
    return (segment[: found[0].start()] if found else segment), len(found)


def _clean(label: str) -> str:
    return re.sub(r"\s+", " ", label).strip(" :-–|")


def _good_anchor(label: str) -> bool:
    return len(re.findall(r"[^\W\d_]", label)) >= 3 and len(label) <= MAX_ANCHOR and not _PERSONAL.search(label)


def _candidates(text: str, start: int, end: int, kind: str):
    """Possibili (etichetta, lato, indice) intorno al valore in text[start:end], dal più vicino al più lontano."""
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    line_end = len(text) if line_end < 0 else line_end
    lines_before = [ln for ln in text[:line_start].split("\n") if ln.strip()]
    lines_after = [ln for ln in text[line_end:].split("\n") if ln.strip()]

    before_same = text[line_start:start]
    label, _ = _values_free(before_same, kind)
    yield _clean(label), "before", len(VALUE_RE.get(kind, VALUE_RE["number"]).findall(before_same[len(label):]))
    if lines_before:  # etichetta sulla riga sopra
        yield _clean(lines_before[-1]), "before", 0
    after_same = text[end:line_end]
    yield _clean(_values_free(after_same.lstrip(), kind)[0] if kind != "text" else after_same), "after", 0
    if lines_after:  # etichetta sulla riga sotto
        yield _clean(lines_after[0]), "after", 0


def learn_rule(text: str, field_name: str, sample: str, choice: str | None = None) -> Rule:
    """Ricava la regola che, applicata a `text`, restituisce di nuovo `sample`. ValueError con il motivo se non ci riesce."""
    kind = teachable_fields().get(field_name)
    sample = sample.strip()
    if kind is None or not sample:
        raise ValueError("campo non valido o valore vuoto")
    if kind == "keyword":
        if choice not in choices(field_name):
            raise ValueError("scegli a quale valore corrisponde il testo")
        if not (_anchor_re(sample).search(text) and _good_anchor(sample)):
            raise ValueError("questo testo non compare nella bolletta (o non è un'etichetta generica)")
        return Rule(field_name, "keyword", _clean(sample), value=choice)
    target = None
    if kind == "text":
        target = sample
    elif m := VALUE_RE[kind].search(sample):  # tollera simboli attorno al valore selezionato («€ 88,40»)
        sample, target = m.group(0), _convert(kind, m)
    if target is None:
        raise ValueError("il valore non ha il formato atteso (numero con virgola, o data come 01/06/2026)")
    rejected = "l'etichetta accanto al valore contiene dati personali o è troppo lunga"
    tried = False
    for m in re.finditer(re.escape(sample), text):
        for label, side, index in _candidates(text, m.start(), m.end(), kind):
            if not _good_anchor(label):
                continue
            rule = Rule(field_name, kind, label, side, index)
            tried = True
            if apply_rule(rule, text) == target:
                return rule
            rejected = "l'etichetta accanto al valore compare più volte con valori diversi"
    raise ValueError(rejected if tried or re.search(re.escape(sample), text) else "il valore non compare nel testo della bolletta")


def learn_layout(text: str, name: str, signature: str, samples: dict[str, tuple[str, str | None]]) -> tuple[Layout, dict[str, str]]:
    """`samples`: campo → (testo di esempio, valore scelto per i campi a scelta). Restituisce (layout, errori per campo)."""
    if signature.casefold() not in text.casefold() or not signature.strip():
        raise ValueError("il nome del fornitore deve comparire nel testo della bolletta")
    rules, errors = [], {}
    for name_, (sample, choice) in samples.items():
        if not sample.strip():
            continue
        try:
            rules.append(learn_rule(text, name_, sample, choice))
        except ValueError as e:
            errors[name_] = str(e)
    return Layout(name.strip() or signature.strip(), signature.strip(), rules), errors


# --- condividere un layout senza dati personali --------------------------------------------------

def report(layout: Layout) -> tuple[str, list[str]]:
    """JSON da condividere (solo etichette e formati, mai valori) e le regole escluse perché sospette."""
    safe, dropped = [], []
    for rule in layout.rules:
        if _good_anchor(rule.anchor):
            safe.append(rule)
        else:
            dropped.append(rule.field)
    return dataclasses.replace(layout, rules=safe).to_json(), dropped

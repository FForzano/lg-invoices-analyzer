"""Offerta attuale descritta da un layout (blocco `offer` del JSON, vedi `app/layouts/README.md`).

Nessuna conoscenza di un fornitore qui: etichette e formula stanno nel layout."""
from __future__ import annotations

import re

from dataclasses import dataclass

from .consumption import DEFAULT_BAND_SPLIT
from .layouts import NUM, Layout, Rule, apply_rule, expand, num

SPREAD_TOLERANCE = 0.0005  # €/kWh: oltre, «prezzo - indice» non è uno spread costante e la formula non è quella attesa
# Nel nome di un'offerta rilevata approssimando un prezzo variabile con l'ultimo applicato: la Home lo segnala
APPROX_SUFFIX = " (prezzo fisso stimato)"


@dataclass
class OfferTerms:
    offer: dict  # campi di `Offer` (senza id/is_current/source)
    pun: float | None = None  # PUN medio del mese (€/kWh), per le ipotesi del confronto
    psv: float | None = None  # PSV del mese (€/Smc)
    approximate: bool = False  # offerta variabile registrata come fissa all'ultimo prezzo applicato


def offer_terms(layout: Layout, section: str, commodity: str, supplier: str | None) -> OfferTerms | None:
    """Offerta della sezione di una fornitura. None se non si riconosce con certezza."""
    spec = layout.offer or {}
    found: dict = {}
    for rule in map(Rule.from_dict, spec.get("rules", [])):
        if rule.only not in (None, commodity) or rule.field in found:
            continue
        if (value := apply_rule(rule, section)) is not None:
            found[rule.field] = value
    if not (supplier and all(k in found for k in ("name", "price_type", "fixed_fee_month"))):
        return None
    terms = {"commodity": commodity, "supplier": supplier, "name": found["name"],
             "fixed_fee_month": found["fixed_fee_month"]}
    if "expires_on" in found:
        terms["expires_on"] = found["expires_on"]
    options = spec.get(commodity, {})
    variable = found["price_type"] == "indexed"
    if variable and "indexed" in options:
        return _indexed(options["indexed"], section, terms)
    if variable and "components" in options:
        return _components(options, section, terms, found)
    # senza formula né indice in bolletta, un variabile si può solo approssimare con l'ultimo prezzo applicato
    if "price" not in found or (variable and not options.get("variable_as_last_price")):
        return None
    if variable:
        terms["name"] += APPROX_SUFFIX
    return OfferTerms({**terms, "price_type": "fixed", "price": found["price"]}, approximate=variable)


def _components(options: dict, section: str, terms: dict, found: dict) -> OfferTerms | None:
    """Offerta indicizzata con le componenti stampate una per una: quelle in `required` sono indispensabili."""
    for name, items in options.get("weighted", {}).items():
        found[name] = _weighted(items, section)
    if any(found.get(name) is None for name in options["required"]):
        return None
    offer = {**terms, "price_type": "indexed", **{name: found.get(name) for name in options["components"]}}
    bands = [found.get(f"pun_f{n}") for n in (1, 2, 3)]
    pun = sum(v * w for v, w in zip(bands, DEFAULT_BAND_SPLIT)) if None not in bands else None
    return OfferTerms(offer, pun=pun, psv=found.get("psv"))


def _weighted(items: list[dict], section: str) -> float | None:
    """Media di prezzi pesata sulle quantità fatturate a ciascuno: `price` ha il prezzo nel gruppo, `quantity` cerca
    la quantità sulla riga con quel prezzo ({value}). Se manca una quantità valgono le quote `default_share`."""
    prices = [re.search(expand(item["price"]), section, re.I) for item in items]
    if not all(prices):
        return None
    quantities = [
        re.search(expand(item["quantity"]).replace("{value}", re.escape(price.group(1))), section, re.I)
        for item, price in zip(items, prices)
    ]
    if all(quantities):
        total = sum(num(q.group(1)) for q in quantities)
        shares = [num(q.group(1)) / total for q in quantities]
    else:
        shares = [item["default_share"] for item in items]
    return sum(num(price.group(1)) * share for price, share in zip(prices, shares))


def _label(anchor: str) -> str:
    return r"\s+".join(re.escape(t) for t in anchor.split())


def _monthly(anchor: str, section: str) -> list[float]:
    """I valori mensili con segno di una riga della formula, es. «Prezzo ... +0,100000 +0,110000»."""
    m = re.search(_label(anchor) + r"((?:\s*[+-]\s*\d+,\d+)+)", section, re.I)
    return [float(v.replace(" ", "").replace(",", ".")) for v in re.findall(r"[+-]\s*\d+,\d+", m.group(1))] if m else []


def _index_values(anchor: str, section: str) -> dict[str, float]:
    """Mese «MM/AAAA» → valore dell'indice, dalle righe «etichetta valore gg.mm.aaaa»."""
    pattern = _label(anchor) + r"\s+" + NUM + r"\s+\d{2}[./](\d{2})[./](\d{4})"
    return {f"{month}/{year}": num(value) for value, month, year in re.findall(pattern, section, re.I)}


def _indexed(spec: dict, section: str, terms: dict) -> OfferTerms | None:
    """Per ogni gruppo di fasce: spread = somma delle righe di prezzo (la prima obbligatoria, sconti dopo) - indice.
    Le fasce si pesano con la ripartizione tipica dei consumi."""
    header = re.search(_label(spec["months"]) + r"((?:\s+\d{2}/\d{4})+)", section, re.I)
    if not header:
        return None
    months = header.group(1).split()
    spread = dispatching = pun = 0.0
    for group in spec["groups"]:
        weight = sum(DEFAULT_BAND_SPLIT[band - 1] for band in group["bands"])
        rows = [_monthly(anchor, section) for anchor in group["price"]]
        index = _index_values(group["index"], section)
        extra = _monthly(group["dispatching"], section)
        if not rows[0] or any(row and len(row) != len(months) for row in rows) or not extra:
            return None
        if any(month not in index for month in months):
            return None
        by_month = [sum(row[i] for row in rows if row) - index[month] for i, month in enumerate(months)]
        if max(by_month) - min(by_month) > SPREAD_TOLERANCE:
            return None
        spread += weight * by_month[-1]
        dispatching += weight * extra[-1]
        pun += weight * index[months[-1]]
    capacity = _monthly(spec["capacity"], section)
    if not capacity:
        return None
    dispatching += sum(row[-1] for a in spec.get("dispatching_add", []) if (row := _monthly(a, section)))
    offer = {**terms, "price_type": "indexed", "index_name": "pun", "loss_pct": spec.get("loss_pct", 0.0),
             "spread": round(spread, 6), "dispatching": round(dispatching, 6), "capacity": capacity[-1]}
    return OfferTerms(offer, pun=round(pun, 6))

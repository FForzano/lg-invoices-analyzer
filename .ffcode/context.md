# lg-invoices-analyzer — project context

App self-hosted per bollette luce/gas e confronto offerte: API JSON Flask + front-end React, un solo container, uso domestico
(di norma in rete locale). Cosa fa e come si usa: `README.md`; design: `PRODUCT.md`, `DESIGN.md`; installazione su
NAS/home server e template (compose, backup, cron, proxy): `deploy/`. Le specifiche originali non sono nel repo pubblico.

## Comandi

I comandi di verifica (test, typecheck, build) stanno in `.ffcode/config.toml`: `ff check` li esegue.

```bash
uv sync && uv run flask --app "app:create_app()" run --debug --port 5001   # API (la 5000 su macOS è di AirPlay)
cd frontend && npm install && npm run dev                                   # http://localhost:5173, inoltra /api a Flask
docker compose up --build                                                   # http://localhost:8080, dati in ./data
```

- I test leggono l'ambiente tramite `app/config.py`: variabili generiche esportate dalla shell (`STORAGE_PATH`,
  `STORAGE_DRIVER`, `ADMIN_EMAIL`) li fanno fallire; i comandi in `config.toml` le tolgono con `env -u`.
- La CI (`.github/workflows/tests.yml`) esegue pytest anche contro PostgreSQL (`TEST_DATABASE_URL`) e test + build del front-end.
  `docker.yml` pubblica l'immagine su GHCR a ogni push su `main` e sui tag `v*`.

## Architettura

Entry point `app/__init__.py` (`create_app`; configurazione da env in `app/config.py`, che ne è l'elenco completo).
Flask serve l'API sotto `/api` e il front-end compilato (`FRONTEND_DIR`). Layer e import ammessi: `.ffcode/architecture.toml`.

- `app/models.py` — dataclass `Bill` e `Offer`: **fonte di verità** per colonne, parsing form/CSV e schema del tool LLM.
- `app/forms.py` — `parse(cls, mapping)`: stringhe → dataclass, guidato dai type hint (virgola decimale, `choices` nei metadata).
- `app/db.py` — repository (`list_*`, `add_bill`, `save_offer`, `get_settings`…), SQL grezzo, nessun ORM.
  `app/database.py` traduce lo stesso SQL (`?`, `:nome`) per SQLite o PostgreSQL.
- `app/migrations/{sqlite,postgres}/` — migrazioni numerate applicate all'avvio (vedi `app/migrations/README.md`).
- `app/services/` — logica di dominio senza Flask: `pricing`, `consumption`, `history`, `alerts`, `verdict`, `seasonality`,
  `power`, `proposal`, `offer_filter`, `paging`, `offers_csv`, `layouts`, `layout_offer`, `extraction`, `arera`.
  Solo `catalog` usa il database.
- `app/analysis.py` — unisce database e servizi (consumo, confronto, verdetto); usata da Home, confronto, proposte, simulazione.
- `app/api/` — un modulo per area, tutti sul blueprint `/api`: solo HTTP. Errori `{"error": …}` (`ApiError`), notifiche in
  `messages: [{level, text}]`, profilo attivo nell'header `X-Profile-Id`. `dump()` serializza dataclass e proprietà calcolate:
  il front-end non le ricalcola.
- `app/auth.py` (login opzionale), `storage.py` (cartella o S3), `mail.py`, `ads.py`, `ratelimit.py`, `cli.py`
  (`import-sqlite`, `upload-pdfs`, `import-offers`), `glossary.py` (testi dei tastini (i)).
- `frontend/src/` — React + TypeScript + Vite + Tailwind: `pages/`, `components/`, `context/`, `lib/` (`api.ts` fa tutte le
  chiamate e il rinnovo della sessione; `types.ts` i tipi delle risposte). `History` e `Teach` sono lazy (Chart.js, PDF.js).

## Invarianti e trappole

- **Lettura bollette: LLM solo come ultima risorsa.** `extraction.extract_text` applica i layout (forniti in
  `app/layouts/` e insegnati in `bill_layouts`); l'LLM parte solo se mancano i campi essenziali (`extraction.REQUIRED`) e c'è
  `ANTHROPIC_API_KEY`. La simulazione pubblica non lo usa mai (`allow_llm=False`). Non aggiungere usi dell'LLM (nemmeno
  riepiloghi) senza chiederlo: la preferenza è evitarlo.
- **Fornitori nuovi: prima un layout, non un parser** (`app/layouts/README.md`). Se manca un'opzione si estende il motore in
  modo generico (`layouts.py`, `layout_offer.py`), senza nomi di fornitori nel codice e senza cambiare il comportamento dei
  layout esistenti. Un PDF può contenere luce e gas (`sections`): `extraction.split_services` lo divide e caricamento e
  simulazione trattano ogni fornitura a sé (una copia del PDF per bolletta). Lettura e offerta passano da
  `extraction.read_fields` / `extraction.offer_terms`. Ordine: fornitori, riserva (`arera.json`), insegnati.
- **Hera** (`app/layouts/hera.json`): gas variabile senza PSV stampato, quindi offerta «fissa» all'ultimo prezzo con suffisso
  `APPROX_SUFFIX` (la Home la segnala). Luce: prezzo al netto del «Risparmio» = PUN + spread, `loss_pct` 0.
- **Nuovo campo di `Bill`/`Offer`**: aggiornare insieme dataclass, una nuova migrazione in **entrambe** le cartelle (mai
  modificare quelle esistenti), `forms.LABELS`, `glossary.HELP`, form e `frontend/src/lib/types.ts`, e (per `Bill`)
  `FIELD_HELP` in `services/extraction.py`. Il salvataggio di un'offerta riscrive tutti i campi: il form deve rimandarli tutti,
  altrimenti si azzerano. `tests/test_migrations.py` fallisce se migrazioni e dataclass divergono.
- **Avvio con più worker gunicorn**: le migrazioni girano in ogni worker; `migrations.migrate_database` le serializza (lock su
  file / lock consultivo). Non chiamare `migrate()` direttamente all'avvio. Il rate limit è in memoria, quindi per worker.
- **Immagine Docker**: gira come `1000:100`, `/data` deve essere scrivibile (`create_app` fallisce con messaggio esplicito);
  gunicorn con `--no-control-socket`. Healthcheck su `/health`. Il guasto più comune è un bind mount senza permessi.
- **Cron**: `POST /offers/import-arera` (URL storico) resta valido per gli script già installati; con login serve `CRON_TOKEN`.
- **Login** (`AUTH_ENABLED`, spento di default): Argon2id, access JWT breve + refresh a rotazione in cookie HttpOnly,
  header anti-CSRF `X-Requested-With`; controlli in `auth.authenticate` (endpoint pubblici in `PUBLIC_ENDPOINTS`). Catalogo
  offerte e PUN/PSV li modificano solo gli amministratori. Con il login spento l'app è a utente unico.
- **Profili**: `bills.profile_id` sempre valorizzato, `offers.profile_id` NULL = catalogo condiviso. Filtra solo il db layer
  (`db.profile_id()` dall'header, limitato ai profili dell'utente): niente query dirette su `bills`/`offers` fuori da `db.py`
  (`cli.py` è l'eccezione). Un'offerta condivisa marcata «attuale» diventa una copia del profilo (stessa `source`, nasconde
  l'originale: `VISIBLE_OFFERS`); `replace_imported_offers` ricarica solo il catalogo condiviso. Località e potenza di default
  stanno in `profiles` (`PROFILE_SETTINGS`), le altre impostazioni sono globali. `profile_id` è in `SYSTEM_FIELDS`
  (mai da form/CSV/LLM).
- **Offerta attuale**: una sola per fornitura e profilo (`db.save_offer`). Quella rilevata dalla bolletta
  (`source = bolletta:<id>`) non sovrascrive una marcata «attuale» a mano. Resta nel confronto anche se scaduta, fuori zona
  o esclusa dai filtri.
- **Formula luce indicizzata** come in bolletta: `(PUN + spread + dispacciamento + capacità) × (1 + perdite)`;
  `dispatching_extra` si somma dopo (dispacciamento fatturato a parte). `avg_price`, se presente, ha precedenza.
- **Stagionalità**: le impostazioni `pun`/`psv` sono medie annue; `analysis` le moltiplica per `season_multiplier` sui mesi
  di consumo. I prezzi recenti (`pun_recent`, `psv_recent`) si adottano solo su richiesta; finché `pun == pun_recent` la
  rilevazione da bolletta non tocca PUN/PSV.
- Il confronto esclude per costruzione trasporto, oneri, imposte, bonus sociali e canone TV: non aggiungerli. Le offerte con
  dati insufficienti sono saltate e segnalate, non bloccano il confronto.
- `commodity` vale `power` / `gas` in DB e codice. `consumption` è kWh (luce) o Smc (gas), derivato in
  `Bill.with_derived_consumption`. Prezzi in €/kWh o €/Smc.
- **Luce+gas** (`Offer.dual_with`): `arera.pair_dual_fuel` abbina le metà e scarta le non abbinabili; restano fuori dal
  confronto singolo e sono valutate sulla somma delle due.
- **Zone** (`Offer.zones`): `pricing.available_in` esclude le offerte che non coprono la località (tutte quelle con zone se è
  vuota). `settings.value` è testo: non tornare a `REAL`, i codici ISTAT perderebbero lo zero iniziale.
- **Codici XML ARERA** (`services/arera.py`): in parte dalle specifiche ufficiali del SII, in parte dedotti dai dati.
  Unità non riconosciute → offerta scartata, non indovinata. `source = arera:<COD_OFFERTA>`. I testi del venditore
  (condizioni, fine periodo, recesso) si mostrano e non entrano nei calcoli.
- **Durata**: `terms_end` (`services/alerts.py`) = `started_on` + `duration_months`, avviso 60 giorni prima e dopo.
- **Potenza impegnata** (`services/power.py`): dal picco dello storico in bolletta; fuori dal confronto offerte.
- **Proposte**: valutare non salva nulla; salvate in `proposals` (per profilo, `terms` = JSON dei campi di `Offer`), fuori da
  catalogo e confronti; solo singola fornitura.
- Il testo di pypdf incolla le celle delle tabelle (es. `2,148,01F1` = 2,1 kW + 48,01 kWh): nei layout si leggono con
  `pattern`, e ogni campo derivato va controllato (`all_or_none`, somma delle fasce).
- **Layout insegnati**: `layouts.learn_rule` ricava la regola (etichetta + lato + indice) e la verifica sul testo. Una regola
  non contiene mai valori; `layouts.report` esporta solo etichette (scartando quelle con dati personali). Non estenderlo con
  testo della bolletta, nemmeno mascherato.
- **Dati personali**: mai PDF o testi di bollette nel repo; in `tests/fixtures/` solo estratti anonimi.

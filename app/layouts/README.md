# Layout di lettura forniti con l'app

Tutta la lettura a regole delle bollette è in questi file `*.json`, che `services/layouts.py` carica a ogni lettura: prima quelli dei fornitori (`antenore.json`, `hera.json`), poi quelli di riserva (`arera.json`, le etichette comuni, provate su qualsiasi bolletta), poi quelli insegnati dagli utenti; l'LLM viene solo dopo. Un campo già letto non viene sovrascritto. Nel codice non ci sono regole legate a un fornitore.
Il formato di base è quello esportato da «Layout di lettura → Segnala»: solo il nome del fornitore e, per ogni campo, l'etichetta accanto al valore.

Per aggiungere un fornitore da una segnalazione:

1. Controlla che il JSON non contenga dati personali (etichette tipo «Cliente Mario Rossi», codici, numeri lunghi): in tal caso togli la regola.
2. Salvalo come `app/layouts/<fornitore>.json`.
3. Scrivi un test con un estratto *anonimo* di testo (`tests/fixtures/`) che inventa i valori e verifica i campi letti (vedi `tests/test_layouts.py`).

Un file non valido viene ignorato, non blocca la lettura (un test controlla che si carichino tutti). Se a un fornitore serve qualcosa che le opzioni non esprimono, la si aggiunge in modo generico al motore, mai con codice dedicato.

## Opzioni avanzate

Si scrivono a mano (la pagina «Insegna» produce solo le regole di base). Sono tutte facoltative. Esempi completi: `hera.json` e `antenore.json`.

Del layout:

- `sections`: espressione regolare che apre la sezione di ogni fornitura. Un PDF con luce e gas viene diviso e le regole si applicano a ogni sezione. Il layout vale solo se il testo la contiene.
- `exclusive`: il layout descrive tutta la bolletta e i layout di riserva si saltano. Serve quando leggerebbero valori sbagliati.
- `fallback`: layout di riserva, provato su qualsiasi bolletta dopo quelli dei fornitori (`signature` vuota).
- `all_or_none`: gruppi di campi validi solo se letti tutti (es. le tre fasce).
- `bands_tolerance`: scarto ammesso (kWh) tra somma delle fasce e consumo; predefinito 0,5.
- `offer`: come ricavare l'offerta attuale (sotto).

Di una regola:

| Chiavi | Cosa leggono |
|---|---|
| `pattern` (al posto di `anchor`) | un'espressione regolare con il valore in un gruppo (tre per le date: giorno, mese anche a parole, anno); `{num}` è un numero all'italiana. Serve per celle incollate e formati particolari |
| `pattern` + `count`, `pick`, `each` | la serie di valori `each` dentro il gruppo catturato |
| `only` (`power`, `gas`) | la regola vale solo per quella fornitura (va dopo quelle che leggono `commodity`) |
| `title` | testo riscritto con le iniziali maiuscole |
| `unit` | il primo numero seguito da quell'unità, su una riga con l'etichetta (es. `"unit": "€/mese"`) |
| `count` + `pick` (`last`, `max`, `min`) | una serie di esattamente `count` valori consecutivi dopo l'etichetta |
| `pick: "sum"`, `index`, `minus` | la somma, su tutte le righe con l'etichetta, di `valore[index]` (meno `valore[minus]`) |

Le tre fasce lette da un layout vengono scartate se la loro somma non torna con il consumo. `mc` si calcola da consumo e coefficiente C, il consumo annuo dalle tre fasce annue.

## Offerta attuale (`offer`)

- `offer.rules`: regole per `name`, `price_type` (`fixed` o `indexed`), `fixed_fee_month` (indispensabili), `price`, `expires_on` e, se stampate, le componenti dell'offerta indicizzata, `pun_f1`…`pun_f3` e `psv`.
- `offer.<fornitura>.components` e `required`: i campi che compongono l'offerta indicizzata e quelli senza cui non si rileva. `weighted` calcola un campo come media di prezzi pesata sulle quantità fatturate (`price`, `quantity` con `{value}` al posto del prezzo trovato, `default_share`).
- `offer.gas.variable_as_last_price`: un variabile senza formula leggibile si registra come fisso all'ultimo prezzo, segnalandolo.
- `offer.power.indexed`: formula con una colonna per mese. `months` è l'etichetta della riga dei mesi (`MM/AAAA`); ogni voce di `groups` ha `bands` (es. `[2, 3]`), `index` (righe «etichetta valore data» del PUN), `price` (righe con segno, la prima obbligatoria, poi gli sconti) e `dispatching`; `capacity`, `dispatching_add` e `loss_pct` completano. Lo spread è prezzo meno indice: se cambia da un mese all'altro l'offerta non si rileva.

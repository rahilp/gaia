# Practice companies

Three made-up, messy companies to test and demo GAIA on, next to Crunchy Fit (`demo/golden`). Nothing here
is real: names, numbers and emails are generated.

| Company | Folder | Catalog | Systems | Tables | What makes it hard |
|---|---|---|---|---|---|
| Harbor Mutual Health, a health insurer | `insurer` | `gaia_insurer` | enrollment, claims, providers | 5 | A member is two columns (subscriber and dependent number); birth dates are text; coverage that is still open ends on 9999-12-31; most columns are sensitive, so the model sees masked samples |
| Fern & Field Home, a retailer | `retailer` | `gaia_retail` | web shop, stores, merchandising | 6 | The web shop keeps cents and the stores dollars; item numbers are zero-padded text in one system and numbers in another; test orders sit among real ones |
| Ironvale Pump & Valve, a manufacturer | `manufacturer` | `gaia_mfg` | SAP, machine monitoring, quality | 6 | SAP's German field names; item texts in three languages multiply rows; weights in grams and kilograms; order numbers without their leading zeros |

```bash
make practice COMPANY=insurer                                                 # data, a full run with the fake model, scores
python demo/generate_demo_data.py --company insurer --out demo/data/insurer --as-of 2026-12-22   # only the data
```

The same `--as-of` date and seed always give the same files. Freshness and future-date rules compare with
today's clock, so with an old `--as-of` every table looks stale.

The fake model only knows Crunchy Fit's abbreviations, so its scores here are a floor to compare a real model
with, not a target. Don't teach it these names.

## The answers

Each folder's `golden/` has the same files as `demo/golden`, and `demo/evaluate.py` scores them with
`golden=<folder>`. Additions:

- `issues.yaml`: `rule` is one right answer and `rows` is exactly how many rows it fails.
- `mapping.yaml`: `transform` and `expr` may list several right answers; `also_on` holds the other columns of a
  composite key; `fix` is the right way to stop a join multiplying rows; `row_filters` are rows to leave out;
  `traps` are joins that look right and match nothing. The last three aren't scored yet.

`tests/e2e/test_practice_companies.py` proves every answer against the data. If you change a generator, run it.

To load one into a Databricks dev workspace, the dev-only loader (`gaia.demo.load`) takes `--company insurer`.
Each company gets its own catalog.

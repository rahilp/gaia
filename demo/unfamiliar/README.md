# Data Gaia has never seen

Gaia was built and tested around the demo gym and three small practice companies. This folder runs it on public
data from fields it was never written for, to find where it struggles. It is a test only: nothing here is in the
wheel, and **nothing in Gaia should be tuned to these tables**. When one shows a gap, fix the general case.

```bash
D=/tmp/unseen
python demo/unfamiliar/fetch.py $D            # downloads about 100 MB; no data is committed
python demo/unfamiliar/run.py $D read         # every table, profiled one at a time (about 2 minutes)
python demo/unfamiliar/run.py $D floor        # drafts with the test suite's fake model
python demo/unfamiliar/run.py $D ceiling      # the same, told which columns are keys
python demo/unfamiliar/run.py $D queries      # the same, plus one saved query for each true link
python demo/unfamiliar/shapes.py $D           # odd column types and names, personal data, building SQL
python demo/unfamiliar/run.py $D real         # PAID: a real model, needs DATABRICKS_HOST and DATABRICKS_TOKEN
```

Only `real` calls an AI service. It sends the public data to a model endpoint, creates nothing in the workspace, and
stops at `--max-calls` (100) or `--max-tokens` (1,000,000). On 2026-12-23 it reached the token limit after 73 calls
(about $0.22), with quality rules drafted for 8 of 21 tables. After the fixes (D-212 to D-217) it finished in 87 calls
(about $0.25), run with `--max-calls 140 --max-tokens 2000000`. These datasets are public, so a model may have seen
them in training: a good answer here is not proof for a customer's own columns.

`floor` and `ceiling` bracket what a real model could do:
whatever is still wrong with `ceiling` is wrong in Gaia's own code. `truth.yaml` has the right answers, checked
against the files with DuckDB rather than with Gaia. Results land in `$D/_results`.

| Folder | What it is | Why it's here | Source | License |
|---|---|---|---|---|
| `baseball` | Players, teams, batting, pitching | Three-column keys, `2B` and `SO` as names, camelCase | Lahman database, Chadwick Bureau | CC BY-SA 3.0 |
| `flights` | 336,776 flights, planes, weather | No simple key, links between different names, blanks written `NA` | nycflights13 | CC0 |
| `museum` | Tate artists and artworks | Free text, `artistId` to `id` | tategallery/collection | CC0 |
| `routes` | Airlines, airports, routes | No header row, blanks written `\N` | OpenFlights | ODbL |
| `italia` | Daily regional health figures | Italian names | Protezione Civile | CC BY 4.0 |
| `tokyo` | Call-center counts | Japanese names, digits and hyphens in names | Tokyo Metropolitan Government | MIT (repository) |
| `world` | Countries | JSON: structs up to 3 levels, arrays | mledoze/countries | ODbL |
| `security` | 111 CVE records | JSON nested throughout, 4 top-level columns | CVE Program | CVE terms of use |
| `energy` | Energy by country and year | 130 columns | Our World in Data | CC BY 4.0; some third-party data under its own terms |
| `epidemic` | COVID-19 cases by place | 1,147 columns named like `1/22/20` | Johns Hopkins CSSE | CC BY 4.0 |
| `health` | RAND insurance experiment | Cryptic names (`mdvis`, `ghindx`), no key | statsmodels | Public domain |

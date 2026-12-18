# Gaia by Insight Global

**AI drafts. Your people approve.** Gaia reads your Unity Catalog, drafts column meanings, data quality
rules, source-to-target mappings and KPI definitions, and routes each draft to the right person. Nothing
reaches your catalog until someone approves it, and every decision is recorded.

![Home](screenshots/home.png)

## What you can do here

- **Home** shows what needs you now: data health, approval progress, decisions waiting by module, AI
  spend, and your next move.
- **Column meanings**: approve or correct business names and descriptions. Approved ones are written as
  Unity Catalog comments.
- **Data quality**: review drafted rules, run them and follow incidents.
- **Mapping**: build a target model, review proposed mappings and joins, and generate the pipeline code.
- **KPIs**: pick the official version of each metric and publish it as a metric view.
- **Review queue**: everything waiting for you, across modules.

![Data quality](screenshots/data-quality.png)

## Who sees what

Everyone signs in with their Databricks identity. Data owners see items about their tables, engineers
review and run jobs, and admins manage modules and settings. The app acts as its own service principal and
records each decision under the signed-in user.

![Column meanings](screenshots/column-meanings.png)

![KPIs](screenshots/kpis.png)

## Help

Open **Help** in the app, or see `docs/USER_GUIDE.md` and `docs/INSTALL_DATABRICKS.md` in the Gaia repo.

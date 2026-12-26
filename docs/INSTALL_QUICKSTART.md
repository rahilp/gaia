# Installing GAIA: the plain-English guide

This guide walks you through putting GAIA into a customer's Databricks, one step at a time. You don't need
to know Databricks well. If a step asks you to type something, copy it exactly.

It's for two people:

- **You, the installer.** You run a few commands from your own computer.
- **The customer's Databricks admin.** They give you four pieces of information before you start, run one
  file for you halfway through, and click through four steps in the GAIA app at the end.

Allow about an hour, plus however long the admin takes to run their file. You do this once per customer.

The full technical guide, with every option and every error, is [INSTALL_DATABRICKS.md](INSTALL_DATABRICKS.md).

---

## The whole install at a glance

1. Get what you need from the customer (four facts, and an admin who's free).
2. Set up your computer (one time only).
3. Get the GAIA code and sign in to the customer's Databricks.
4. Write a short answers file.
5. Download the finished GAIA app.
6. Do a practice run that changes nothing.
7. Run the real install.
8. The customer's admin runs one file, and you press Enter.
9. Open GAIA and finish the Get started steps.

---

## Step 1. Get what you need from the customer

Send the customer's Databricks admin this list a few days before the install.

| What | What it looks like | Where they find it |
|---|---|---|
| **Workspace URL** | `https://abc-1234567890.cloud.databricks.com` | The web address in the browser when they have Databricks open. Keep only the part up to `.com` or `.net`. |
| **SQL warehouse id** | `1a2b3c4d5e6f7a8b` | In Databricks, **SQL Warehouses** in the left menu, click the warehouse GAIA should use, and copy the **ID** on its **Overview** tab. |
| **A catalog for GAIA** | `acme_gaia` | The admin creates a new catalog for GAIA to keep its own tables in (**Catalog** in the left menu, then **Create catalog**). It must exist before you start. GAIA makes its own `gaia` schema inside it. |
| **A service principal for GAIA** | `1b2c3d4e-...` | The account GAIA's jobs run as, so they don't depend on a person. The admin makes one under **Settings**, **Identity and access**, **Service principals**, sends you its **application id**, and gives you the **Service Principal User** role on it. |
| **An admin who's free during the install** | | Someone who is both a **metastore admin** and a **workspace admin**. Halfway through, they run one file for you (Step 8). It takes them about ten minutes. |

Also ask them to check that these are switched on in the workspace (most are by default): Unity Catalog,
serverless compute for jobs, Databricks Apps, and the system tables `system.access` and `system.query`.
The practice run in Step 6 checks all of them for you, so if one is off you'll find out there.

You also need your own login to the customer's Databricks, with **CAN MANAGE** on that SQL warehouse.

## Step 2. Set up your computer (one time only)

Install these four things. Each link has instructions for Mac and Windows.

1. **Git**, to download the GAIA code: [git-scm.com/downloads](https://git-scm.com/downloads).
2. **Python 3.11 or newer** and **uv**, which GAIA's installer runs on:
   [python.org/downloads](https://www.python.org/downloads/) and [docs.astral.sh/uv](https://docs.astral.sh/uv/getting-started/installation/).
3. **The Databricks CLI**, which lets your computer talk to Databricks:
   [Install the Databricks CLI](https://docs.databricks.com/dev-tools/cli/install.html).
4. **The GitHub CLI**, which downloads the finished GAIA app: [cli.github.com](https://cli.github.com/).
   After installing, open Terminal and run `gh auth login`, then follow the prompts.

To check they're all there, open Terminal and run these. Each should print a version number:

```bash
git --version
python3 --version
uv --version
databricks --version
gh --version
```

## Step 3. Get the GAIA code and sign in to the customer's Databricks

**The first time ever**, download the code:

```bash
git clone https://github.com/rahilp/gaia
cd gaia
```

**Every time after that**, go into the folder and get the latest version:

```bash
cd gaia
git pull
```

Now sign in to the customer's Databricks. Use their workspace URL from Step 1:

```bash
databricks auth login --host https://abc-1234567890.cloud.databricks.com
```

A browser window opens. Log in as yourself, then come back to Terminal.

## Step 4. Write the answers file

This small file tells the installer which workspace, warehouse and catalog to use. Make a copy of the
example and name it after the customer. Keep it in your home folder, not inside the `gaia` folder:

```bash
cp platforms/databricks/config/install.example.yaml ~/acme-gaia.yaml
```

Open `~/acme-gaia.yaml` in any text editor. At the top you'll see the lines under **Required** and **Recommended**. Replace
the example values with the customer's, so it looks like this:

```yaml
version: 1

# -- Required --
workspace:
  host: https://abc-1234567890.cloud.databricks.com
warehouse_id: 1a2b3c4d5e6f7a8b
state: { catalog: acme_gaia, schema: gaia }

# -- Recommended --
jobs:
  run_as: service_principal
  service_principal: 1b2c3d4e-0000-1111-2222-333344445555
```

- `host` is the workspace URL.
- `warehouse_id` is the SQL warehouse id.
- `service_principal` is the application id of GAIA's service principal. Only trying GAIA out? Write
  `run_as: installer` instead and delete the `service_principal` line. The jobs then run as you.
- `catalog` is the catalog the admin made for GAIA. Leave `schema: gaia` as it is.

Leave everything else in the file alone. Every other choice (which tables GAIA reads, which AI models it
uses, who else is an admin) is made in the app afterwards. Save the file. Never put passwords or tokens in
it; the installer refuses them.

## Step 5. Download the finished GAIA app

Customers get a compiled version of GAIA, with no readable source code. Download it:

```bash
make fetch-release
```

This gets the version that belongs to the code you have. The installer checks that the two match.

When it finishes, it prints the name of a file ending in `.whl` in the `releases` folder, something like:

```
releases/gaia-<version>-cp311-cp311-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl
```

That long name is the file you'll pass to the installer. Copy the whole line it printed. In the commands
below, replace `<the .whl file>` with it (paste it right after `WHEEL=`, with no spaces), for example
`WHEEL=releases/gaia-<version>-cp311-...whl` with the full name in place of the dots.

## Step 6. Do a practice run that changes nothing

This checks everything and shows you what will happen, without touching the customer's Databricks:

```bash
make install-check ANSWERS=$HOME/acme-gaia.yaml WHEEL=<the .whl file>
```

The first time, it spends a minute or two setting itself up. Then it prints a table of checks. Each line
says **PASS**, **WARN**, **SKIP** or **FAIL**.

- **No FAIL:** go on to Step 7.
- **Any FAIL:** the line says what's wrong and how to fix it. The most common ones are in
  [If something goes wrong](#if-something-goes-wrong). Fix it and run the practice again.

## Step 7. Run the real install

```bash
make install ANSWERS=$HOME/acme-gaia.yaml WHEEL=<the .whl file>
```

What you'll see:

1. The same table of checks as the practice run.
2. A summary of what it's about to do, then the question **Proceed? [y/N]**. Type `y` and press Enter.
3. A few minutes of work while it sends GAIA to Databricks.
4. Then it **stops and waits** with a box that starts with **ADMIN STEP**. That's Step 8.

## Step 8. The customer's admin runs one file, and you press Enter

GAIA never gives itself access to the customer's data. The admin does that, by running files the installer
has just written for them. The **ADMIN STEP** box lists them, with their full paths. Usually:

- `grants-1.sql`: the admin opens a **SQL editor** in Databricks, pastes it in and runs it. If you chose only part of
  a schema or catalog, it has a query that returns more lines. They run those lines too.
- `grants-1-permissions.sh`: the admin runs it from their own Terminal with the Databricks CLI.
- Sometimes a line asking them to add GAIA to a group in the **Account console**, so GAIA can learn from
  past queries. This is optional.

Send the admin those files (they're in your `gaia/.gaia/install/...` folder, as the box shows). When they
say they're done, press **Enter** in your Terminal. The installer checks the access is really there before
it carries on.

**Can't wait?** Press `Ctrl+C` to stop. When the admin is done, carry on where you left off with:

```bash
make install-resume ANSWERS=$HOME/acme-gaia.yaml WHEEL=<the .whl file>
```

After you press Enter, the installer finishes on its own (about 10 to 20 minutes). At the end it prints a
summary with:

- **The GAIA app's web address.** Send this to the customer.
- Anything still to do. There's usually one small one: a second file for the admin,
  `grants-2-after-setup.sql`, which they run the same way as the first. Nothing is blocked while it waits.

## Step 9. Open GAIA and finish the Get started steps

The admin opens the app's web address. **Home** shows one list, **Get started**, and nothing else until
GAIA has read the first tables. GAIA does nothing with the customer's data until the first three steps are done.

![The Get started steps on Home](images/install/get-started-card.png)

1. **Approve the AI models.** Click **Approve**. This says the customer is OK with GAIA using the
   Databricks-hosted AI models it lists. Nothing is sent to a model before this.
2. **Agree that GAIA keeps copies of sensitive data.** Click **I agree**. GAIA keeps masked samples of data
   in its own schema, so the customer should protect that schema like their other sensitive tables.

   ![The Get started steps after both approvals](images/install/get-started-after-approvals.png)

3. **Choose which tables GAIA looks at.** Click **Choose tables**. Tick whole
   catalogs or schemas, or pick single tables. Below the list, GAIA shows the access lines the Databricks
   admin needs to run for those tables. Click **Download grants**, have the admin run them in a SQL editor,
   then click **Save**. **Back to Get started** at the top returns to the list. If the data is still in Salesforce, a
   database or another system, **My data isn't here yet** drafts how to bring it in.

   ![Settings, Scope: picking tables, with the grants to run underneath](images/install/scope-picker.png)

4. **Say who knows the data.** Click **Add people** and name someone for each part of the business. GAIA asks them
   what it can't work out. This can wait: until then GAIA asks the admin.
5. **Pick what you want help with.** Click **Choose** and turn on Data quality, Mapping, KPIs, Pipelines or
   Governance. Some ask which schema to write to first. This can wait too.
6. **GAIA reads the tables and drafts what they mean.** Nothing to click: it starts once the first three steps are
   done. If GAIA can't read a table yet, this step shows **Get the script** instead: have the admin run it in
   Databricks, then click **Try again**.

When GAIA has read the first tables, the list makes way for **Waiting for you**. That's the install finished.

**What happens next:** GAIA looks at the chosen tables every night at 02:30 UTC, or straight away from
**Jobs → Find and describe tables**. Its drafts then show up in **To review** for people to approve.
Add the customer's engineers and table owners in **Settings → Users and roles**.
Give a role only to people who may see the data: in GAIA they can see values from every table in scope, even from
tables they can't open in Databricks. The
[user guide](USER_GUIDE.md), also on the app's **Help** page, covers day-to-day use.

---

## If something goes wrong

| What you see | What to do |
|---|---|
| `command not found` | One of the tools from Step 2 isn't installed, or Terminal needs closing and opening again. |
| **W1 FAIL**: the CLI points at another workspace | Run the `databricks auth login` command from Step 3 again with this customer's URL. |
| **W5 FAIL**: the warehouse | The warehouse id is wrong, or you don't have CAN MANAGE on it. Ask the admin. |
| **W6 FAIL**: endpoint not READY | An AI model isn't running. The admin checks **Serving** in Databricks. |
| **W7 FAIL**: catalog missing | The admin hasn't created GAIA's catalog yet, or the name in your answers file is spelled differently. |
| **W8 FAIL**: system schemas | The admin needs to turn on the `system.access` and `system.query` system tables. |
| It stopped halfway with an error | Fix what the error says, then run `make install-resume ANSWERS=$HOME/acme-gaia.yaml WHEEL=<the .whl file>`. It skips the parts already done. |
| "answers changed; rerun with --restart" | You edited the answers file mid-install. Run `make install ANSWERS=$HOME/acme-gaia.yaml WHEEL=<the .whl file> ARGS=--restart`. |
| The app says PERMISSION_DENIED | The admin hasn't run `grants-1.sql` yet, or ran an old copy. |

For anything else, see the troubleshooting table in [INSTALL_DATABRICKS.md](INSTALL_DATABRICKS.md#11-troubleshooting).

## Installing a newer version later

From the `gaia` folder, download the new release and run the upgrade. It reuses the answers you gave the
first time:

```bash
git checkout -- platforms/databricks/config/gaia.yaml
git pull
make fetch-release
make upgrade WHEEL=<the new .whl file it printed>
```

Run it as the same person who did the install. Then an admin opens **Settings → Updates** in the app and
clicks **Apply update** if it asks.

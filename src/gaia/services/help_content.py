"""The help behind Ask Gaia on every page (D-282): what a page is for, what to do on the step that is open, the words
on it and the questions people ask there. The help chat answers from the same texts and from the user guide.

``**Bold**`` is the name of something on the screen: a button, a step, a page or a setting, written the way the
screen writes it. ``tests/unit/test_help_content.py`` fails when a name here is no longer on any screen."""

from __future__ import annotations

from dataclasses import dataclass, field

Pairs = tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Step:
    """One step of a page, or one section of it."""

    title: str
    do: tuple[str, ...]
    staff: bool = False  # only engineers and admins do this one; others are told so


@dataclass(frozen=True)
class Page:
    title: str
    what: str
    do: tuple[str, ...] = ()  # for a page without steps
    steps: dict[str, Step] = field(default_factory=dict)
    words: tuple[str, ...] = ()
    asked: Pairs = ()
    guide: str = ""  # the part of the user guide about it


WORDS: dict[str, str] = {
    "Draft": "A suggestion from Gaia that nobody has approved yet. It changes nothing.",
    "Approve": "Accept a draft. Only approved drafts are used or written to the catalog.",
    "95% confident": "How sure Gaia is of a draft, based on the evidence it found.",
    "Second model": (
        "Another AI model that checks high-confidence drafts. When it disagrees, a person decides."
    ),
    "Unity Catalog": "The Databricks list of your tables and what they mean, often called the catalog.",
    "Publish": "Write approved work to the catalog, where everyone in Databricks can use it.",
    "Meaning": "The business name and description of a column.",
    "Key": (
        "The column or columns that identify one row of a table. A business key is one people "
        "use, such as an order number."
    ),
    "Business owner": "The person responsible for an area's data and what it means.",
    "Quality rule": "A condition a table should always meet, such as: the order date is never in the future.",
    "Incident": "A problem found in a table, such as a sudden increase in blank values.",
    "Correction": (
        "A better value for a bad one. It appears in a corrected table next to the original, "
        "which doesn't change."
    ),
    "Glossary": "Your company's terms and their definitions.",
    "Lineage": "The tables a table is made from, and the tables and reports that use it.",
    "Module": "A part of Gaia that an admin can turn on or off, such as Data quality.",
    "Mapping": "How each column of a new table is filled from the tables you already have.",
    "Join": "How rows of two tables are combined, for example by customer number.",
    "Pipeline": "The job that loads your new tables and keeps them up to date.",
    "Dev and production": "Dev is a safe copy for testing. Production is what people use.",
    "Rows kept aside": (
        "Rows that failed a check during a load, also called quarantine. They stay in a separate "
        "table until someone reviews them."
    ),
    "KPI": "A number used to run the business, such as net revenue.",
    "Certified": "The business owner approved this as the official way to calculate the KPI.",
    "Metric view": "Where Databricks stores a KPI's formula, so every dashboard shows the same number.",
    "Genie": "The Databricks assistant that answers questions about your data in plain words.",
    "Mask": "Hides all or part of a column's values from people who don't need them.",
    "Row filter": "Shows each group only its own rows.",
    "Match ID": "The same number on every record about the same thing.",
    "Business rule": "A definition the business agreed on, such as when a member counts as active.",
    "AI budget": (
        "The AI use an admin allows per month. When it is used up, drafting stops until the next month."
    ),
    "Role": "What you can do in Gaia. Yours is under your name, at the bottom of the menu.",
}

PAGES: dict[str, Page] = {
    "Home": Page(
        "Home",
        "What needs your attention, and your progress through each stage.",
        do=(
            "Start with the first line under **Waiting for you**. Its button opens the right page.",
            (
                "**Setup progress** shows every stage from loading data to running it. Select a stage to "
                "open it."
            ),
            (
                "Or type a goal, such as “check the quality of our orders”, and press **Plan it**. Gaia "
                "writes the steps, and nothing runs until you press a button."
            ),
        ),
        steps={
            "setup": Step(
                "Get started",
                (
                    "Complete the list in order. The next step is highlighted.",
                    "Steps marked **Can wait** are optional for now.",
                    "This list goes away once Gaia has read your tables.",
                ),
            ),
            "goal": Step(
                "Your goal",
                (
                    (
                        "The left side shows the steps and their progress. Each button opens the right page with "
                        "the details filled in."
                    ),
                    "The right side shows how Gaia read your goal. Correct it there if needed.",
                ),
            ),
        },
        words=("Draft", "Approve", "Unity Catalog"),
        asked=(
            (
                "Can Gaia change my data?",
                (
                    "No. Gaia never changes your own tables. It writes drafts, and only what a person "
                    "approves is written: descriptions in the catalog, and new tables next to the ones you "
                    "have."
                ),
            ),
            (
                "What should I do first?",
                "Press the button on the first line under **Waiting for you**. In a new install, follow "
                "**Get started** from the top.",
            ),
            (
                "Why does Gaia start jobs by itself?",
                (
                    "Gaia prepares drafts as soon as everything they need is ready. These jobs only draft "
                    "and check. An admin can turn this off in **Settings**, under **Schedules**."
                ),
            ),
            (
                "Why is a page missing from my menu?",
                (
                    "That part of Gaia is turned off, or your role doesn't need it. An admin turns parts on "
                    "in **Settings**, under **Modules**, and changes roles under **Users and roles**."
                ),
            ),
        ),
        guide="Say what you want (Home)",
    ),
    "Review queue": Page(
        "To review",
        "Everything that is waiting for a decision.",
        do=(
            "Answer Gaia's questions first. Only a person can settle them.",
            "Approve high-confidence drafts together, or press **Look at them first**.",
            (
                "Review the rest one by one: select a line on the left, read the evidence on the right, "
                "then approve or reject it."
            ),
        ),
        words=("Draft", "Approve", "95% confident", "Second model"),
        asked=(
            (
                "I don't know the answer. What now?",
                (
                    "Press **Ask someone else** to send it to a person who knows, if your role allows it. "
                    "You can also leave it open: an undecided draft changes nothing."
                ),
            ),
            (
                "Can I undo an approval?",
                "Yes. Press **Undo** in the line that appears after your decision. It works for an hour. After that, open the "
                "item and choose **Change it** or **Retire it**. Code, KPIs, pipelines and access changes can only be "
                "changed or retired from their own page.",
            ),
            (
                "Is it safe to approve many at once?",
                (
                    "It is offered only for drafts with a lot of evidence. It leaves out drafts a second "
                    "model doubts, and quality rules that rows break today. You can change any of them later."
                ),
            ),
            (
                "The list is empty. Is that right?",
                (
                    "Turn off **Assigned to me** to see everything you may decide. If it is still empty, "
                    "nothing is waiting for you."
                ),
            ),
        ),
        guide="Reviewing one item",
    ),
    "Review item": Page(
        "Review item",
        "One draft: the proposal, the evidence and what approval does.",
        do=(
            "Read the question at the top and why it matters.",
            "Compare the draft with the evidence below it.",
            (
                "Approve it, or reject it with a reason. To correct it first, change the words and press "
                "**Save and approve**. For code and rules, use **Edit and approve**."
            ),
        ),
        words=("Draft", "Approve", "95% confident"),
        asked=(
            (
                "What happens if I reject it?",
                (
                    "The draft isn't used, and your reason is saved. A rejected item can be put back with "
                    "**Reopen**."
                ),
            ),
            (
                "Why are some values hidden?",
                (
                    "They may be personal data. They stay hidden from you and from the AI until someone says "
                    "the column isn't personal."
                ),
            ),
            (
                "It says I can't approve it. Why?",
                "Some decisions belong to the table's business owner, to security, or to a second person. The page says who. "
                "An admin can make all of them, unless your company asks for two people. "
                "Press **Ask someone else** to pass it on, if your role lets you.",
            ),
        ),
        guide="Reviewing one item",
    ),
    "Asset": Page(
        "Tables",
        "What each table means, its data quality and where it comes from.",
        do=(
            "Select a table on the left to see its details.",
            "Select a column to see or correct its meaning.",
            ("The **Quality** and **Where it comes from** tabs show its checks and the tables behind it."),
        ),
        words=("Meaning", "Key", "Business owner", "Unity Catalog"),
        asked=(
            (
                "A table is missing. How do I add it?",
                "An admin picks the tables in **Settings**, under **Tables**. If your data isn't in Databricks yet, use "
                "**Connect a system** on **Pipelines**.",
            ),
            (
                "A description is wrong. How do I fix it?",
                "For the table, press **Edit** next to its description. For a column, click it and change its meaning. "
                "If you can't change it, ask the table's business owner, who is named on the page.",
            ),
            (
                "Does Gaia change the table when I edit this?",
                "No. Only the description in the catalog changes, and only after someone approves it.",
            ),
        ),
        guide="Meanings",
    ),
    "Business rules": Page(
        "Business rules",
        "Shared definitions your business runs on.",
        do=(
            (
                "Press **Write a rule** and describe it in your own words, or let Gaia find rules in old "
                "code, notes or past queries."
            ),
            "The business owner approves the wording, then an engineer approves the SQL.",
            "Mappings, KPIs and quality checks can then use the rule by name.",
        ),
        words=("Business rule", "Business owner", "Approve"),
        asked=(
            (
                "Why does a rule need two approvals?",
                (
                    "The business owner confirms the wording. An engineer confirms that the SQL matches it. "
                    "An admin can give both."
                ),
            ),
            (
                "What happens when I change a rule?",
                "It needs both approvals again, and everything that uses it goes back to review.",
            ),
        ),
        guide="Business rules",
    ),
    "Glossary": Page(
        "Glossary",
        "Your business terms and definitions. Gaia uses them to work out column meanings.",
        do=(
            "Add a term with **Add or change a term**, or upload a list with **Import a CSV**.",
            ("Add other names under **Synonyms (optional)**, such as an abbreviation used in column names."),
        ),
        words=("Meaning",),
        asked=(
            (
                "What must the CSV file have?",
                (
                    "A column named term and a column named definition. You can add synonyms, separated by a "
                    "semicolon, and owner. Existing terms are replaced."
                ),
            ),
        ),
        guide="Glossary",
    ),
    "Column meanings": Page(
        "Meanings",
        "AI drafts what each table and column means. You review the drafts, and approved ones go "
        "to the catalog.",
        steps={
            "scope": Step(
                "Choose tables",
                (
                    (
                        "Select the tables or schemas Gaia should read, then press **Save tables**. An admin "
                        "does this."
                    ),
                    "Start with a few tables people use. You can add more at any time.",
                ),
            ),
            "find": Step(
                "Find and describe",
                (
                    (
                        "Press **Find and describe tables**. Gaia reads the structure and a small sample, then "
                        "drafts a meaning for every column."
                    ),
                    "You can leave the page while it runs. The drafts appear in the next step.",
                ),
                staff=True,
            ),
            "review": Step(
                "Review meanings",
                (
                    "Answer Gaia's questions first. They are about columns the data doesn't explain.",
                    "Approve high-confidence drafts together, or press **Look at them first**.",
                    "Review the rest one by one, and correct what is wrong.",
                ),
            ),
            "publish": Step(
                "Publish to the catalog",
                (
                    "Approved meanings go to the catalog automatically within minutes.",
                    "If something couldn't be published, this page says why.",
                ),
            ),
            "sync": Step(
                "Keep in sync",
                (
                    "Descriptions are checked every day for changes made outside Gaia.",
                    "If one changed, choose **Keep the new text** or **Restore Gaia's text**.",
                ),
            ),
        },
        words=(
            "Meaning",
            "Key",
            "95% confident",
            "Second model",
            "Unity Catalog",
            "Publish",
            "Genie",
        ),
        asked=(
            (
                "Why is Gaia asking me about a column?",
                "Its name and values don't explain it. Press **Answer** and write what it holds.",
            ),
            (
                "What does personal data mean here?",
                (
                    "Anything about a person: a name, an address, a birth date, or a number that identifies "
                    "them. If a column is marked personal, its values stay hidden."
                ),
            ),
            (
                "I have a list of what the columns mean. Can I use it?",
                (
                    "Yes. When Gaia asks about several columns together, open **I have a list of what they "
                    "mean** and paste it, one column per line. Gaia also reads column comments in Databricks "
                    "the next time it runs."
                ),
            ),
            (
                "Where do approved meanings show up?",
                (
                    "As comments on the table and its columns in Databricks, visible to everyone who can see "
                    "the table."
                ),
            ),
        ),
        guide="Meanings",
    ),
    "Mapping workbench": Page(
        "Mapping",
        "Describe a table you need. Gaia maps it from the tables you have and writes the code.",
        steps={
            "project": Step(
                "Describe the table",
                (
                    "Say what one row should be, such as one row per customer, and choose the source tables.",
                    "Press **Draft the columns with AI**, or list the columns yourself.",
                    "Press **Save and propose mappings**.",
                ),
                staff=True,
            ),
            "propose": Step(
                "Propose mappings",
                (
                    "Gaia looks for the source of each column and how the tables join.",
                    "This runs automatically after you save the table.",
                ),
                staff=True,
            ),
            "review": Step(
                "Review mappings",
                (
                    "Check that each column comes from the right source.",
                    "For a join, check how many rows it keeps and how many it leaves out.",
                    "If a column has no source yet, open it and add one.",
                ),
            ),
            "code": Step(
                "Generate code",
                (
                    (
                        "An engineer or admin presses **Generate and check** once every mapping is approved. "
                        "Gaia writes the code and tests it on your data."
                    ),
                    "If a check fails, Gaia shows the result and suggests a fix to approve.",
                ),
                staff=True,
            ),
            "build": Step(
                "Approve and build",
                (
                    (
                        "Review the check results, then approve the code. The table is created only after "
                        "approval."
                    ),
                    "If the numbers look wrong, don't approve. Go back to the mappings.",
                ),
            ),
        },
        words=("Mapping", "Join", "Key", "Business rule"),
        asked=(
            (
                "Does this change my original tables?",
                (
                    "No. Gaia makes a new table next to them. If you choose to fill a table you already "
                    "have, it adds and updates rows there, and never replaces the table."
                ),
            ),
            (
                "Why can't I press Generate and check?",
                (
                    "It needs two things: every mapping approved, and an engineer or admin to press it. "
                    "Business owners approve their own mappings."
                ),
            ),
            (
                "Why are there fewer rows than I expected?",
                (
                    "A filter or a join leaves rows out. Each one shows how many, and which rows, before you "
                    "approve it."
                ),
            ),
            (
                "Two systems disagree about a value. Which one wins?",
                (
                    "You decide. Gaia suggests an order, such as the most recent value first, and asks the "
                    "business owner."
                ),
            ),
            (
                "How does the table stay up to date?",
                "Once it is built, press **Put it in a pipeline**. A pipeline loads it on a schedule.",
            ),
        ),
        guide="Mapping",
    ),
    "Match records": Page(
        "Match records",
        "Find records in different tables that are about the same thing, such as one customer in "
        "two systems.",
        do=(
            "Open an entry in the list to start.",
            "Press **Look now** after adding tables.",
            "If something is missing, name it under **Did Gaia miss something?**.",
        ),
        steps={
            "rules": Step(
                "Approve the rules",
                (
                    "Read when two records count as the same, and check the example.",
                    "If a rule is wrong for your business, press **Change the rules**.",
                    "Approve the rules when they are right. Your own tables don't change.",
                ),
            ),
            "pairs": Step(
                "Answer unclear pairs",
                (
                    "Compare the two records, and choose **Same** or **Different**.",
                    "If unsure, press **Not sure, skip**. Unanswered pairs stay separate.",
                    "When many pairs share a reason, **They are always the same** answers them together.",
                ),
            ),
            "use": Step(
                "Use the matches",
                (
                    "A table gives records of the same thing one match ID, and is updated every day.",
                    "Press **Combine them into one table** to build one clean table from it.",
                ),
            ),
        },
        words=("Match ID", "Key", "Approve"),
        asked=(
            (
                "What if Gaia matched two records that are different?",
                (
                    "Open **Look at other pairs**, find them and separate them. Your answer overrides any "
                    "rule and is kept."
                ),
            ),
            (
                "Why do some values say Hidden?",
                "They may be personal data. Look the records up by ID in your own system.",
            ),
            (
                "Why is there nothing to match?",
                "Only one table has those records, or your tables already share the same IDs.",
            ),
        ),
        guide="Match records",
    ),
    "Quality": Page(
        "Data quality",
        "Agree on quality rules. Gaia checks them regularly and helps you fix what fails.",
        steps={
            "draft": Step(
                "Draft rules",
                (
                    (
                        "Press **Draft quality rules**. Gaia suggests rules for each table and tests them on "
                        "current data."
                    ),
                    "To add your own, type it under **Write your own rule**, in plain words.",
                ),
                staff=True,
            ),
            "review": Step(
                "Review rules",
                (
                    "For each rule, ask: should this always be true?",
                    (
                        "If rows break it today, look at them first. Gaia recommends approving, changing or "
                        "rejecting the rule."
                    ),
                    "Only approved rules are checked.",
                ),
            ),
            "run": Step(
                "Run checks",
                (
                    "Approved rules run on a schedule. **Run approved rules** checks them now.",
                    "Scores show how much of each table follows its rules.",
                ),
            ),
            "fix": Step(
                "Fix what fails",
                (
                    "Open a failing rule and read the suggested fix.",
                    "If the rule is out of date, press **Apply** to use the corrected rule.",
                    "If the data is wrong, approve the suggested correction, or use **Correct it yourself**.",
                ),
            ),
        },
        words=("Quality rule", "Incident", "Correction", "Business owner"),
        asked=(
            (
                "Who approves a quality rule?",
                "An engineer or admin approves most of them. A rule that depends on how the business works waits for the "
                "table's business owner. When a rule isn't yours to decide, the page says who decides it.",
            ),
            (
                "Does a correction change my original data?",
                (
                    "No. It appears in a corrected table next to the original. Press **Take back** to remove "
                    "it."
                ),
            ),
            (
                "Why does Gaia say it has no correction?",
                (
                    "The data doesn't show the right value. If you know it, use **Correct it yourself**, or "
                    "tell the owner of the source system."
                ),
            ),
            (
                "A rule fails but the data is fine. What do I do?",
                "The rule is wrong. Under **Fix what fails**, press **Apply** if Gaia suggests a better one. If not, open "
                "the rule and choose **Change it** or **Retire it**.",
            ),
            (
                "What is the difference between a warning and an error?",
                "An error is a serious problem. A warning needs a review.",
            ),
        ),
        guide="Data quality",
    ),
    "Pipelines": Page(
        "Pipelines",
        "Load your new tables on a schedule and check every load.",
        steps={
            "build": Step(
                "Draft pipelines",
                (
                    "Gaia writes the code from your approved mappings. Nothing runs yet.",
                    "Confirm where each table's data comes from, if asked.",
                    "If your data is still in another system, press **Connect a system**.",
                ),
                staff=True,
            ),
            "review": Step(
                "Review code",
                (
                    "Decide what happens to rows that fail each check.",
                    "Then approve the schedule and the code.",
                ),
                staff=True,
            ),
            "dev": Step(
                "Test in dev",
                (
                    (
                        "Press **Deploy to dev and run**. It loads into a separate place and can't touch the "
                        "tables people use."
                    ),
                    "**Last test** shows whether it finished and how many rows were loaded.",
                ),
                staff=True,
            ),
            "release": Step(
                "Release",
                (
                    "The list shows what must be done before release.",
                    "Review what will change and the possible cost, then approve the release.",
                ),
                staff=True,
            ),
            "watch": Step(
                "Run and watch",
                (
                    "See each load, its rows and its cost.",
                    "Press **Run now** to load once outside the schedule.",
                    "Problems appear here, with what to do about them.",
                ),
            ),
        },
        words=("Pipeline", "Dev and production", "Rows kept aside", "Mapping"),
        asked=(
            (
                "My data is in Salesforce or another system. How do I bring it in?",
                "Open **Draft pipelines** and press **Connect a system**. Gaia drafts the setup or writes a handoff for "
                "your data team. Never type a password in Gaia: a Databricks admin signs in to the system in Databricks.",
            ),
            (
                "Why can't I release it?",
                "Something is still waiting: a check, the schedule, a test in dev or an approval. The **Release** "
                "step lists what, and whether it takes a second person.",
            ),
            (
                "Someone changed the code in Databricks. What happens?",
                (
                    "Gaia detects it. Press **Restore the approved code**, or **Keep the edit** if the "
                    "change was right."
                ),
            ),
        ),
        guide="Pipelines",
    ),
    "KPI library": Page(
        "KPIs",
        "Agree on one official formula for each KPI.",
        steps={
            "find": Step(
                "Find KPIs",
                (
                    "Press **Find KPIs now**. Gaia reads the calculations in past queries and dashboards.",
                    "Versions of the same KPI are grouped for you to choose from in the next step.",
                ),
                staff=True,
            ),
            "choose": Step(
                "Choose versions",
                (
                    "See how the versions differ and how often each is used.",
                    "**Compare the versions** shows the result of each one on your data.",
                    (
                        "Choose the official one and press **Make it official**. If two are different KPIs, keep "
                        "both."
                    ),
                ),
            ),
            "library": Step(
                "KPI library",
                (
                    "Your official KPIs, with who approved each one and when.",
                    "To add one, say what it measures and press **Write the formula**.",
                ),
            ),
            "publish": Step(
                "Publish",
                (
                    "Official KPIs go to Databricks automatically within minutes.",
                    "If one couldn't be published, this page shows why and a suggested fix.",
                ),
            ),
        },
        words=("KPI", "Certified", "Metric view", "Business owner", "Genie"),
        asked=(
            (
                "Who decides which version is official?",
                "The table's business owner, someone who decides for them, or an admin.",
            ),
            (
                "Why does my change wait for someone else?",
                (
                    "A new formula changes a number others rely on, so a second person checks it. The old "
                    "formula stays in use until then. An admin can do both, unless your company asks for two "
                    "people."
                ),
            ),
            (
                "Where can I use an official KPI?",
                "In dashboards, in SQL and in Genie. It is a metric view in Databricks.",
            ),
        ),
        guide="KPIs",
    ),
    "Governance": Page(
        "Governance",
        "Decide who can see sensitive data. Nothing changes until someone approves it.",
        steps={
            "who": Step(
                "Choose who decides",
                (
                    "Choose the groups that can see real values. Everyone else sees them hidden or in part.",
                    "Review how each kind of data is hidden, then press **Save**. An admin does this.",
                ),
            ),
            "find": Step(
                "Find what's exposed",
                (
                    "Press **Check who can see data** to find personal data that too many people can read.",
                    "This changes nothing. Suggestions appear in the next step.",
                ),
            ),
            "review": Step(
                "Review changes",
                (
                    "Open a change to see who used the table lately and what may stop working.",
                    "Press **Approve and apply** to make the change, or reject it with a reason.",
                ),
            ),
            "watch": Step(
                "Watch for changes",
                (
                    "Approved protection is checked every day.",
                    "If someone changed it in Databricks, choose whether to restore it.",
                    "**Taken off** lists removed protection. You can propose putting it back.",
                ),
            ),
        },
        words=("Mask", "Row filter", "Business owner", "Approve"),
        asked=(
            (
                "Who can see personal data, such as emails, before it is masked?",
                (
                    "Everyone who can read the table in Databricks, until a mask hides the column. A mask "
                    "only works after someone with the security role, or an admin, approves it."
                ),
            ),
            (
                "What will people see after I approve a mask?",
                (
                    "The groups you chose still see real values. Everyone else sees them hidden, in part or "
                    "as a code. The change shows an example."
                ),
            ),
            (
                "Can I undo it?",
                "Yes. Open the change and press **Propose removing it**. That needs an approval too.",
            ),
            (
                "Who can approve these changes?",
                "People with the security role, and admins.",
            ),
        ),
        guide="Governance",
    ),
    "Run": Page(
        "Jobs",
        "Current jobs, schedules and recent runs.",
        do=(
            "Most jobs start automatically.",
            "Press **Run now** to start one early. The button is off while the job runs.",
            "If a run failed, the page says why and what to do.",
        ),
        words=("AI budget", "Draft"),
        asked=(
            (
                "Can I leave the page while a job runs?",
                "Yes. The result is on this page when you come back.",
            ),
            (
                "A job failed. What should I do?",
                (
                    "Read the reason on the page. Gaia already tried again if that could help. A missing "
                    "permission needs an admin."
                ),
            ),
            (
                "Is it safe to cancel a job?",
                "Yes. Saved work stays, and running it again finishes the rest.",
            ),
        ),
        guide="Running jobs",
    ),
    "Audit": Page(
        "Audit",
        "Who did what, and when. Data values are never shown.",
        do=(
            "Choose a kind of record, then filter by date, person or item.",
            "**Is the log intact?** shows whether the record is complete and unchanged.",
            "**Download everything** saves all records for the dates on the page.",
        ),
        words=("Approve", "Role"),
        asked=(
            (
                "Can anyone change or delete the record?",
                (
                    "Changes can be detected. The log is sealed and checked every day. See **Is the log "
                    "intact?**."
                ),
            ),
            (
                "How do I show an auditor why something was approved?",
                (
                    "Open the item and press **Evidence pack (zip)**. It has every version, decision and AI "
                    "call behind it."
                ),
            ),
            (
                "Does Gaia keep what I ask in Help?",
                ("It records that you asked and how much AI was used, but never the question or the answer."),
            ),
        ),
        guide="For auditors",
    ),
    "Settings": Page(
        "Settings",
        "Settings for everyone who uses Gaia. Only admins can see them.",
        do=(
            "Choose a section on the left, make your changes, then press **Save changes**.",
            "Jobs use saved changes from their next run.",
        ),
        steps={
            "tables": Step(
                "Tables",
                (
                    "Select the tables or schemas Gaia should read. Reading them changes nothing.",
                    "You see which tables are added and removed before you save.",
                    "If Gaia can't read them yet, this page has a script for your Databricks admin.",
                ),
            ),
            "modules": Step(
                "Modules",
                (
                    "Turn on only what you need. You can add more later.",
                    "Some need a place to write to first. Gaia suggests one.",
                ),
            ),
            "schedules": Step(
                "Schedules",
                (
                    "Change when a job runs, or turn it off.",
                    "The switches here also control what starts automatically.",
                ),
            ),
            "alerts": Step(
                "Alerts",
                (
                    "Paste a webhook address from Teams or Slack, and press **Send a test**.",
                    "Gaia then sends a message when a decision is needed.",
                ),
            ),
            "roles": Step(
                "Users and roles",
                (
                    "Press **Add someone**, choose a person or group, and select their roles.",
                    (
                        "Viewers can only look. Owners decide on their own tables. Engineers run and build. "
                        "Admins can do everything."
                    ),
                    "Give roles to groups when you can, so people can join and leave without changes here.",
                ),
            ),
            "owners": Step(
                "Business owners",
                (
                    "Create an area for each part of the business, with its tables.",
                    "Name the owner, and who decides in Gaia day to day. Questions go to them.",
                    "A schema name is enough, such as crm.",
                ),
            ),
            "ai": Step(
                "Models and budget",
                (
                    "Choose the models, and press **Test the connection**.",
                    (
                        "Set the AI limit for a run and for a month. When it's used up, drafting stops. Approved "
                        "rules and pipelines keep running."
                    ),
                ),
            ),
            "privacy": Step(
                "Privacy",
                (
                    "Choose whether the AI gets a few sample values. Personal data is hidden first.",
                    (
                        "Personal data is masked in Gaia, unless an admin turns that off for a few hours with a "
                        "reason."
                    ),
                ),
            ),
            "review": Step(
                "Review and publishing",
                (
                    "Set the confidence needed before drafts can be approved together.",
                    (
                        "Choose what is written to the catalog, and whether it may replace what someone else "
                        "wrote."
                    ),
                ),
            ),
            "reading": Step(
                "Reading data",
                (
                    "The defaults fit most companies.",
                    "Lower the numbers if reading is slow or costly.",
                ),
            ),
            "audit": Step(
                "Audit and logs",
                (
                    "Set how long the record is kept, and who can read it.",
                    "Turn on **Legal hold** when nothing may be deleted.",
                ),
            ),
            "grants": Step(
                "Grants",
                (
                    "Give the script to your Databricks admin to run. Gaia doesn't run it.",
                    "Do this again after you add a catalog or schema.",
                ),
            ),
            "updates": Step(
                "Updates",
                ("See which version is installed.", "Press **Apply update** when a new one is ready."),
            ),
            "history": Step(
                "History",
                (
                    "Every settings change, with who made it and why.",
                    "Use **Go back to an older version** if a change was wrong.",
                ),
            ),
            "demo": Step(
                "Demo",
                ("Clears the demo and starts it over.", "This can't be undone, and only works on demo data."),
            ),
        },
        words=("Role", "Business owner", "AI budget", "Unity Catalog"),
        asked=(
            (
                "How do I give a colleague access?",
                "Open **Users and roles**, press **Add someone**, pick them and choose a role. **Viewer** is enough to look "
                "around.",
            ),
            (
                "How do I limit what Gaia spends on AI?",
                (
                    "Open **Models and budget** and set the most tokens in one run and in a month. When the "
                    "month's are used up, drafting stops until the next month."
                ),
            ),
            (
                "Is it safe to turn a module off?",
                (
                    "Yes. Its jobs stop, and its work is kept unless you ask to delete it. Its tables and "
                    "masks stay in place."
                ),
            ),
            (
                "I changed something and it went wrong. How do I go back?",
                "Open **History** and use **Go back to an older version**.",
            ),
        ),
        guide="Settings",
    ),
}

# Not about one page. The Help page lists them first, and the chat finds them from anywhere.
GENERAL: Pairs = (
    (
        "What does Gaia do?",
        (
            "Gaia prepares your data in Databricks for AI and reporting. It drafts what your tables "
            "mean, what good data looks like, how to combine tables and how KPIs are calculated. "
            "People review the drafts, and approved work goes to Databricks."
        ),
    ),
    (
        "What does the AI get to see?",
        (
            "Names and descriptions of tables and columns, counts, past queries, what people write "
            "in Gaia, and a few sample values unless an admin turns that off. Values identified as "
            "personal are masked first, unless an admin has turned masking off for a while. Gaia "
            "only uses the models an admin approved."
        ),
    ),
    (
        "Is my data sent outside our company?",
        (
            "Gaia runs inside your company's Databricks and keeps its work there. To write drafts, "
            "it sends the AI models names, descriptions, past queries and a few sample values. "
            "Values identified as personal are masked first, unless an admin has turned masking off "
            "for a while. The models are listed in **Settings**, under **Models and budget**. Where "
            "they run depends on your company's setup, so ask your Databricks admin. If an admin "
            "adds a webhook, email addresses or a Git repository, Gaia sends messages or code there "
            "too."
        ),
    ),
    (
        "What does Gaia cost?",
        (
            "Jobs, queries, the app and the AI models count toward your Databricks bill. The amount "
            "depends on your tables and your contract, and isn't known here. An admin limits the AI "
            "in **Settings**, under **Models and budget**. For the price of Gaia itself, ask whoever "
            "brought it in."
        ),
    ),
    (
        "How long does Gaia take?",
        (
            "The first read takes about a minute for each table. You can leave the page. Anything "
            "that needs you appears on **Home**."
        ),
    ),
    (
        "How do I add a person to Gaia?",
        "An admin opens **Settings**, then **Users and roles**, presses **Add someone**, picks them and chooses a role. "
        "**Viewer** is enough to look around. If Gaia doesn't open for them at all, a Databricks admin has to let them "
        "use the app first.",
    ),
    (
        "How do I sign out?",
        (
            "Gaia has no sign-out of its own, because you sign in with your Databricks account. "
            "Close the page when you are done. On a shared computer, sign out of Databricks and "
            "close the browser too."
        ),
    ),
    (
        "Does Gaia work on a phone?",
        (
            "Yes, in the phone's browser, at the same address. The menu opens with the arrows at the "
            "top left. A computer is easier for wide tables and code."
        ),
    ),
    (
        "I approved something by mistake. How do I undo it?",
        "Press **Undo** in the line that appears after your decision. It works for an hour. After that, open the item "
        "and choose **Change it** or **Retire it**. Code, KPIs, pipelines and access changes can only be changed or "
        "retired from their own page.",
    ),
    (
        "What happens after I approve something?",
        (
            "Approved descriptions and KPIs go to Databricks within minutes. Approved quality rules "
            "are checked from then on. For anything else, the page says what happens before you "
            "approve."
        ),
    ),
    (
        "How do I answer Gaia's questions?",
        "Open **To review**. Press **Answer** under a question and say what the column holds. If you don't know, press "
        "**Ask someone else**, or leave it open.",
    ),
    (
        "What can I do with my role?",
        (
            "A viewer can only look. An owner answers questions and decides on their own tables and "
            "KPIs. An engineer runs jobs, reviews and builds. Security decides who may see data. An "
            "auditor reads the audit log. An admin can do everything. Your role is under your name, "
            "at the bottom of the menu."
        ),
    ),
    (
        "What happens when the AI budget is used up?",
        (
            "Drafting stops until the next month, and this chat answers from the written help. "
            "Approved rules, pipelines and published work keep running."
        ),
    ),
    (
        "Can this chat answer questions about my data?",
        (
            "No. It explains how to use Gaia. It can't see your tables, and it can't approve or "
            "change anything. Databricks' assistant Genie can answer questions about your data. When "
            "it is ready, **Ask in Genie** is on Home."
        ),
    ),
    (
        "Who do I ask when I'm stuck?",
        (
            "A Gaia admin in your company. They can change your role, turn on modules and see why a "
            "job failed."
        ),
    ),
)

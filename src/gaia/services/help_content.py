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
    "Draft": "Something Gaia wrote and nobody has approved yet. It changes nothing.",
    "Approve": "You agree with a draft. Only then does Gaia use it or write it to the catalog.",
    "95% confident": "How sure Gaia is of a draft, from the evidence it found. Look closest at the low ones.",
    "Second model": "Another AI model that checks the drafts Gaia is sure about. When it disagrees, you decide.",
    "Unity Catalog": "Where Databricks keeps the list of your tables and what they mean. Often just called the catalog.",
    "Publish": "Write approved work to the catalog, where everyone in Databricks can use it.",
    "Meaning": "The plain name and description of a column.",
    "Key": "The column, or columns, that tell one row of a table from every other row. A business key is one people use, "
    "such as an order number.",
    "Business owner": "The person who answers for an area's data, and says what it means.",
    "Quality rule": "Something that should always be true of a table, such as: the order date is never in the future.",
    "Incident": "A problem Gaia noticed in a table, such as a sudden jump in blank values.",
    "Correction": "A better value for a bad one. It shows in a corrected table next to the original, which stays as it is.",
    "Glossary": "Your company's own terms, and what each one means.",
    "Lineage": "Which tables a table is made from, and which tables and reports use it.",
    "Module": "A part of Gaia that an admin can turn on or off, such as Data quality.",
    "Mapping": "How each column of a new table is filled from the tables you already have.",
    "Join": "How rows of two tables are put together, for example by customer number.",
    "Pipeline": "The job that loads your new tables and keeps them up to date.",
    "Dev and production": "Dev is a safe copy to try things in. Production is what people really use.",
    "Rows kept aside": "Rows that failed a check during a load, also called quarantine. They wait in a table of their own until someone looks at them.",
    "KPI": "A number the business steers by, such as net revenue.",
    "Certified": "The business owner made this way of calculating a KPI the official one.",
    "Metric view": "Where Databricks keeps a KPI's formula, so every dashboard gets the same number.",
    "Genie": "Databricks' own assistant that answers questions about your data in plain words.",
    "Mask": "Hides a column's values, or part of them, from people who don't need to see them.",
    "Row filter": "Shows each group only its own rows.",
    "Match ID": "The same number on every record that is about the same thing.",
    "Business rule": "A definition the business agreed on, such as when a member counts as active.",
    "AI budget": "How much AI use an admin allows in a month. When it is used up, Gaia stops drafting until the next month.",
    "Role": "What you are allowed to do in Gaia. Yours is under your name, at the bottom of the menu.",
}

PAGES: dict[str, Page] = {
    "Home": Page(
        "Home",
        "Your starting point. It shows what needs you now, and how far along the whole journey is.",
        do=(
            "Start with the first line under **Waiting for you**. Its button opens the right page.",
            "**Your way through** shows every stage from bringing data in to running it. Press a stage to open it.",
            "Or type what you want in the box, such as “check the quality of our orders”, and press **Plan it**. "
            "Gaia writes the steps, and nothing runs until you press a button.",
        ),
        steps={
            "setup": Step(
                "Get started",
                (
                    "Work down the list. The highlighted step is the next one.",
                    "Steps marked **Can wait** hold nothing up.",
                    "When Gaia has read your tables, this list makes way for the normal Home page.",
                ),
            ),
            "goal": Step(
                "Your goal",
                (
                    "The left side has the steps, with what is done and what is next. A button opens the right page "
                    "with everything filled in.",
                    "The right side says how Gaia read your goal. Correct it there if it got something wrong.",
                ),
            ),
        },
        words=("Draft", "Approve", "Unity Catalog"),
        asked=(
            (
                "Can Gaia change my data?",
                "No. Gaia never changes your own tables. It writes drafts, and only what a person approves is written: "
                "descriptions in the catalog, and new tables next to the ones you have.",
            ),
            (
                "What should I do first?",
                "Press the button on the first line under **Waiting for you**. In a new install, follow "
                "**Get started** from the top.",
            ),
            (
                "Why does Gaia start jobs by itself?",
                "When everything a draft needs is ready, Gaia prepares it so it's waiting for you. These are only drafts "
                "and checks. An admin can turn this off in **Settings**, under **Schedules**.",
            ),
            (
                "Why is a page missing from my menu?",
                "Either that part of Gaia is turned off, or your role doesn't need it. An admin turns parts on in "
                "**Settings**, under **Modules**, and changes roles under **Users and roles**.",
            ),
        ),
        guide="Say what you want (Home)",
    ),
    "Review queue": Page(
        "To review",
        "Everything in Gaia that waits for a decision, in one place.",
        do=(
            "If Gaia has questions, answer those first. Only a person can settle them.",
            "Approve the drafts Gaia is sure about together, or press **Look at them first**.",
            "Go through the rest one by one: pick a line on the left, read why Gaia thinks so on the right, then approve "
            "or reject it.",
        ),
        words=("Draft", "Approve", "95% confident", "Second model"),
        asked=(
            (
                "I don't know the answer. What now?",
                "Press **Ask someone else** to send it to a person who knows, if your role lets you. You can also leave "
                "it open: a draft nobody decides on changes nothing.",
            ),
            (
                "Can I undo an approval?",
                "Yes. Press **Undo** in the line that appears after your decision. It works for an hour. After that, open the "
                "item and choose **Change it** or **Retire it**. Code, KPIs, pipelines and access changes can only be "
                "changed or retired from their own page.",
            ),
            (
                "Is it safe to approve many at once?",
                "Gaia only offers it for drafts with a lot of evidence. It leaves out the ones a second model doubts, and quality "
                "rules that rows break today. "
                "You can change any of them later.",
            ),
            (
                "The list is empty. Is that right?",
                "Turn off **Assigned to me** to see everything you may decide. If it is still empty, nothing waits for you.",
            ),
        ),
        guide="Reviewing one item",
    ),
    "Review item": Page(
        "Review item",
        "One draft in full: what Gaia proposes, why, and what happens when you approve it.",
        do=(
            "Read the box at the top. It says what Gaia asks and why it matters.",
            "Compare the draft with the evidence below it.",
            "Then approve it, or reject it and say why. To correct it first, change the words and press **Save and "
            "approve**. For code and rules, use **Edit and approve**.",
        ),
        words=("Draft", "Approve", "95% confident"),
        asked=(
            (
                "What happens if I reject it?",
                "Gaia doesn't use it, and keeps your reason. A rejected item can be put back with **Reopen**.",
            ),
            (
                "Why are some values hidden?",
                "They may be personal data. Gaia hides them from you and from the AI until someone says the column isn't "
                "personal.",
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
        "Every table Gaia reads: what it means, how good its data is and where it comes from.",
        do=(
            "Pick a table on the left. What it holds shows on the right.",
            "Click a column to see its meaning, or to correct it.",
            "The **Quality** and **Where it comes from** tabs show its checks, and the tables behind it.",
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
        "One list of the definitions your business runs on, so everyone uses the same one.",
        do=(
            "Press **Write a rule** and say it in your own words, or let Gaia find rules in old code, notes or past "
            "queries.",
            "The business owner approves the words, then an engineer approves the SQL.",
            "After that, mappings, KPIs and quality checks can use the rule by its name.",
        ),
        words=("Business rule", "Business owner", "Approve"),
        asked=(
            (
                "Why does a rule need two approvals?",
                "The business owner knows if the words are right. An engineer knows if the SQL does what the words say. "
                "An admin can give both.",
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
        "The words your business uses, with their meaning. Gaia reads them when it works out what a column holds.",
        do=(
            "Add a word with **Add or change a term**, or bring in a whole list with **Import a CSV**.",
            "Add other names for it under **Synonyms (optional)**, such as an abbreviation used in column names.",
        ),
        words=("Meaning",),
        asked=(
            (
                "What must the CSV file have?",
                "A column named term and a column named definition. You can add synonyms, separated by a semicolon, and "
                "owner. A term that is already there is replaced.",
            ),
        ),
        guide="Glossary",
    ),
    "Column meanings": Page(
        "Meanings",
        "Gaia works out what each table and column means. You correct it and approve it, and the catalog gets the result.",
        steps={
            "scope": Step(
                "Choose tables",
                (
                    "Tick the tables or whole schemas Gaia should read, then press **Save tables**. An admin does this.",
                    "Start with a few tables people really use. You can add more at any time.",
                ),
            ),
            "find": Step(
                "Find and describe",
                (
                    "Press **Find and describe tables**. Gaia reads the structure and a small sample, then drafts a meaning "
                    "for every column.",
                    "You can leave the page while it works. The drafts show up in the next step.",
                ),
                staff=True,
            ),
            "review": Step(
                "Review meanings",
                (
                    "Answer Gaia's questions first. They are about columns the data doesn't explain.",
                    "Approve the ones Gaia is sure about together, or press **Look at them first**.",
                    "Go through the rest one by one, and correct what is wrong.",
                ),
            ),
            "publish": Step(
                "Publish to the catalog",
                (
                    "Usually there is nothing to do: approved meanings go to the catalog within minutes.",
                    "If something couldn't be published, this page says why.",
                ),
            ),
            "sync": Step(
                "Keep in sync",
                (
                    "Gaia checks every day if someone changed a description outside Gaia.",
                    "If so, choose **Keep the new text** or **Restore Gaia's text**.",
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
                "Its name and values don't say enough, and Gaia doesn't want to guess. Press **Answer** and write what it "
                "holds. The next person won't have to ask.",
            ),
            (
                "What does personal data mean here?",
                "Anything about a person: a name, an address, a birth date, or a number that stands for them. When "
                "Gaia isn't sure, it asks you. Say that a column is personal, and its values stay hidden.",
            ),
            (
                "I have a list of what the columns mean. Can I use it?",
                "Yes. When Gaia asks about several columns together, open **I have a list of what they mean** under them "
                "and paste it, one column on each line. "
                "A comment on the column in Databricks works too: Gaia reads it the next time.",
            ),
            (
                "Where do approved meanings show up?",
                "As comments on the table and its columns in Databricks, where everyone who can see the table can read them.",
            ),
        ),
        guide="Meanings",
    ),
    "Mapping workbench": Page(
        "Mapping",
        "Describe a table you need. Gaia works out how to fill it from the tables you have, and writes the code.",
        steps={
            "project": Step(
                "Describe the table",
                (
                    "Say what one row should be, such as one row per customer, and pick the tables it comes from.",
                    "Press **Draft the columns with AI**, or list the columns yourself.",
                    "Press **Save and propose mappings** when it looks right.",
                ),
                staff=True,
            ),
            "propose": Step(
                "Propose mappings",
                (
                    "Gaia looks for the source of each column and for how the tables join.",
                    "This runs by itself after you save the table. Come back when it's done.",
                ),
                staff=True,
            ),
            "review": Step(
                "Review mappings",
                (
                    "Check each line: does this column really come from there?",
                    "For a join, look at how many rows it keeps and how many it leaves out.",
                    "When a column has no source yet, open it and say where it comes from.",
                ),
            ),
            "code": Step(
                "Generate code",
                (
                    "An engineer or admin presses **Generate and check**, once every mapping is approved. Gaia writes the code from what you approved, and tests it on your data.",
                    "If a check fails, Gaia says what it found and suggests a fix to approve.",
                ),
                staff=True,
            ),
            "build": Step(
                "Approve and build",
                (
                    "Read what the checks found, then approve the code. Only then does Gaia make the table.",
                    "If the numbers don't look right, don't approve. Go back to the mappings instead.",
                ),
            ),
        },
        words=("Mapping", "Join", "Key", "Business rule"),
        asked=(
            (
                "Does this change my original tables?",
                "No. Gaia makes a new table next to them. If you choose to fill a table you already have, it adds and "
                "updates rows there, and never replaces the table.",
            ),
            (
                "Why can't I press Generate and check?",
                "It needs two things: every mapping approved, and an engineer or admin to press it. If you are a "
                "business owner, approve the mappings that are yours and ask an engineer to do the rest.",
            ),
            (
                "Why are there fewer rows than I expected?",
                "A filter or a join leaves rows out. Each one says how many, and Gaia shows the rows before you approve it.",
            ),
            (
                "Two systems disagree about a value. Which one wins?",
                "You decide. Gaia suggests an order, such as the most recent value first, and asks the business owner.",
            ),
            (
                "How does the table stay up to date?",
                "Once Gaia has built it, press **Put it in a pipeline**. A pipeline loads it on a schedule.",
            ),
        ),
        guide="Mapping",
    ),
    "Match records": Page(
        "Match records",
        "Finds records in different tables that are about the same thing, such as one customer in two systems.",
        do=(
            "Gaia lists what it found in more than one table. Open one to start.",
            "Press **Look now** if you added tables and want Gaia to look again.",
            "If something is missing, name it under **Did Gaia miss something?**.",
        ),
        steps={
            "rules": Step(
                "Approve the rules",
                (
                    "Read when Gaia calls two records the same, and look at the example.",
                    "If a rule isn't right for your business, press **Change the rules**.",
                    "Approve them when they make sense. Your own tables don't change.",
                ),
            ),
            "pairs": Step(
                "Answer unclear pairs",
                (
                    "Compare the two records side by side, and choose **Same** or **Different**.",
                    "Not sure? Press **Not sure, skip**. A pair nobody answers stays separate.",
                    "When many pairs are there for the same reason, **They are always the same** answers them together.",
                ),
            ),
            "use": Step(
                "Use the matches",
                (
                    "Gaia wrote a table that gives records of the same thing one match ID, and updates it every day.",
                    "Press **Combine them into one table** to build one clean table from it.",
                ),
            ),
        },
        words=("Match ID", "Key", "Approve"),
        asked=(
            (
                "What if Gaia matched two records that are different?",
                "Open **Look at other pairs**, find them and separate them. Your answer counts more than any rule, and "
                "Gaia remembers it.",
            ),
            (
                "Why do some values say Hidden?",
                "They may be personal data. Look the two records up by their ID in your own system.",
            ),
            (
                "Why is there nothing to match?",
                "Only one table lists that thing, or your tables already use the same IDs for it.",
            ),
        ),
        guide="Match records",
    ),
    "Quality": Page(
        "Data quality",
        "Agree on what good data looks like. Gaia checks it regularly, and helps you fix what isn't right.",
        steps={
            "draft": Step(
                "Draft rules",
                (
                    "Press **Draft quality rules**. Gaia suggests rules for each table and tries them on today's data.",
                    "Know a rule already? Type it under **Write your own rule**, in plain words.",
                ),
                staff=True,
            ),
            "review": Step(
                "Review rules",
                (
                    "Ask yourself for each rule: should this always be true?",
                    "If rows break it today, look at them first. Gaia says whether it would approve, change or reject the rule.",
                    "Only approved rules are checked.",
                ),
            ),
            "run": Step(
                "Run checks",
                (
                    "Approved rules run by themselves on a schedule. **Run approved rules** checks them now.",
                    "The scores show how much of each table follows its rules.",
                ),
            ),
            "fix": Step(
                "Fix what fails",
                (
                    "Open a failing rule and read what Gaia suggests.",
                    "If the rule is out of date, press **Apply** to use the corrected rule.",
                    "If the data is wrong, approve Gaia's correction, or use **Correct it yourself**.",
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
                "No. It shows in a corrected table next to the original. Press **Take back** to remove it.",
            ),
            (
                "Why does Gaia say it has no correction?",
                "The data doesn't show what the right value is, and Gaia doesn't guess. If you know it, use "
                "**Correct it yourself**, or tell whoever owns the source system.",
            ),
            (
                "A rule fails but the data is fine. What do I do?",
                "The rule is wrong. Under **Fix what fails**, press **Apply** if Gaia suggests a better one. If not, open "
                "the rule and choose **Change it** or **Retire it**.",
            ),
            (
                "What is the difference between a warning and an error?",
                "An error counts as a serious problem. A warning means someone should have a look.",
            ),
        ),
        guide="Data quality",
    ),
    "Pipelines": Page(
        "Pipelines",
        "Turns approved mappings into jobs that load your new tables on a schedule and check every load.",
        steps={
            "build": Step(
                "Draft pipelines",
                (
                    "Gaia writes the code from your approved mappings. Nothing is running yet.",
                    "Confirm where each table's data comes from, if Gaia asks.",
                    "Is your data still in another system? Press **Connect a system**.",
                ),
                staff=True,
            ),
            "review": Step(
                "Review code",
                (
                    "Decide on the checks first: what should happen to a row that fails?",
                    "Then approve the schedule and the code.",
                ),
                staff=True,
            ),
            "dev": Step(
                "Test in dev",
                (
                    "Press **Deploy to dev and run**. It loads into a safe place, and can't touch the tables people use.",
                    "**Last test** shows if it finished and how many rows came in. Is that what you expected?",
                ),
                staff=True,
            ),
            "release": Step(
                "Release",
                (
                    "The list shows what must be done before this can go live.",
                    "Read what will change and what it may cost, then approve the release.",
                ),
                staff=True,
            ),
            "watch": Step(
                "Run and watch",
                (
                    "See each load, how many rows came in and what it cost.",
                    "Press **Run now** to load once outside the schedule.",
                    "Problems show here, with what to do about them.",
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
                "Gaia notices and asks. Press **Restore the approved code**, or **Keep the edit** if the change was right.",
            ),
        ),
        guide="Pipelines",
    ),
    "KPI library": Page(
        "KPIs",
        "Agree on one official way to calculate each KPI, so every report shows the same number.",
        steps={
            "find": Step(
                "Find KPIs",
                (
                    "Press **Find KPIs now**. Gaia reads how people calculate numbers in past queries and dashboards.",
                    "It groups the different versions of the same KPI, for you to choose from in the next step.",
                ),
                staff=True,
            ),
            "choose": Step(
                "Choose versions",
                (
                    "Read how the versions differ, and how often each is used.",
                    "**Compare the versions** shows what each one comes to on your data.",
                    "Pick the official one and press **Make it official**. If two are really different KPIs, keep both.",
                ),
            ),
            "library": Step(
                "KPI library",
                (
                    "These are your official KPIs, with who approved each one and when.",
                    "To add one Gaia didn't find, say what it measures and press **Write the formula**.",
                ),
            ),
            "publish": Step(
                "Publish",
                (
                    "Official KPIs go to Databricks by themselves within minutes.",
                    "If one couldn't be published, this page says why and shows Gaia's fix.",
                ),
            ),
        },
        words=("KPI", "Certified", "Metric view", "Business owner", "Genie"),
        asked=(
            (
                "Who decides which version is official?",
                "The business owner of the table, or someone who decides for them. An admin can too.",
            ),
            (
                "Why does my change wait for someone else?",
                "A new formula changes a number that others rely on, so a second person checks it. Until then the old "
                "formula stays in use. An admin can do both, unless your company asks for two people.",
            ),
            (
                "Where can I use an official KPI?",
                "In dashboards, in SQL and in Genie. It is in Databricks as a metric view.",
            ),
        ),
        guide="KPIs",
    ),
    "Governance": Page(
        "Governance",
        "Decide who may see sensitive data. Gaia suggests changes, and nothing changes until someone approves them.",
        steps={
            "who": Step(
                "Choose who decides",
                (
                    "Pick the groups that may see real values. Everyone else sees them hidden or in part.",
                    "Look at how each kind of data is hidden, then press **Save**. An admin does this.",
                ),
            ),
            "find": Step(
                "Find what's exposed",
                (
                    "Press **Check who can see data**. Gaia looks for personal data that too many people can read.",
                    "It only looks. Its suggestions show up in the next step.",
                ),
            ),
            "review": Step(
                "Review changes",
                (
                    "Open a change and read who used the table lately and what may stop working.",
                    "Press **Approve and apply** to make the change, or reject it and say why.",
                ),
            ),
            "watch": Step(
                "Watch for changes",
                (
                    "Gaia checks every day that the approved protection is still there.",
                    "If someone changed it in Databricks, you choose whether to put it back.",
                    "**Taken off** lists protection that was removed. You can propose putting it back.",
                ),
            ),
        },
        words=("Mask", "Row filter", "Business owner", "Approve"),
        asked=(
            (
                "Who can see personal data, such as emails, before it is masked?",
                "Everyone Databricks lets read the table, until a mask hides the column. A mask only works after someone "
                "with the security role, or an admin, approves it.",
            ),
            (
                "What will people see after I approve a mask?",
                "Groups you chose still see real values. Everyone else sees them hidden, in part or as a code. The change "
                "shows an example before you approve it.",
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
        "What Gaia is doing now, what it does by itself, and how the last runs went.",
        do=(
            "You rarely need this page: most jobs start by themselves.",
            "Press **Run now** to start one early. Its button is off while it already runs.",
            "If a run failed, the page says what went wrong and what to do.",
        ),
        words=("AI budget", "Draft"),
        asked=(
            (
                "Can I leave the page while a job runs?",
                "Yes. It keeps going, and the page shows how it went when you come back.",
            ),
            (
                "A job failed. What should I do?",
                "Read what the page says about it. Gaia already tried again if that could help. A missing permission needs an "
                "admin.",
            ),
            (
                "Is it safe to cancel a job?",
                "Yes. What it saved stays, and running it again finishes the rest.",
            ),
        ),
        guide="Running jobs",
    ),
    "Audit": Page(
        "Audit",
        "The record of who did what and when. It never shows data values.",
        do=(
            "Pick a kind of record, then filter by date, person or item.",
            "**Is the log intact?** shows if the record is complete and unchanged.",
            "**Download everything** saves all of it for the dates on the page.",
        ),
        words=("Approve", "Role"),
        asked=(
            (
                "Can anyone change or delete the record?",
                "Not without it showing. Gaia seals the log and checks it every day. Look under **Is the log intact?**.",
            ),
            (
                "How do I show an auditor why something was approved?",
                "Open the item and press **Evidence pack (zip)**. It has every version, decision and AI call behind it.",
            ),
            (
                "Does Gaia keep what I ask in Help?",
                "It records that you asked and how much AI it used, never the words of your question or the answer.",
            ),
        ),
        guide="For auditors",
    ),
    "Settings": Page(
        "Settings",
        "How Gaia works for everyone here. Only admins see it, and most teams only change the first few sections.",
        do=(
            "Pick a section on the left. Change what you need, then press **Save changes**.",
            "Nothing changes until you save, and jobs use it from their next run.",
        ),
        steps={
            "tables": Step(
                "Tables",
                (
                    "Tick the tables or schemas Gaia should read. Reading them changes nothing.",
                    "Gaia shows what comes in and what drops out before you save.",
                    "If Gaia can't read them yet, this page has a script for your Databricks admin.",
                ),
            ),
            "modules": Step(
                "Modules",
                (
                    "Turn on only what you want help with. You can add the rest later.",
                    "Some need a place to write to first. Gaia suggests one when you turn them on.",
                ),
            ),
            "schedules": Step(
                "Schedules",
                (
                    "Change when a job runs, or turn it off.",
                    "The switches here also decide what Gaia may start by itself.",
                ),
            ),
            "alerts": Step(
                "Alerts",
                (
                    "Paste a webhook address from Teams or Slack, and press **Send a test**.",
                    "Gaia then sends a message when it needs someone.",
                ),
            ),
            "roles": Step(
                "Users and roles",
                (
                    "Press **Add someone**, pick a person or group, and choose what they may do.",
                    "Viewer only looks. Owner decides about their own tables. Engineer runs and builds. Admin can do "
                    "everything.",
                    "Give roles to groups when you can. Then nothing changes here when people come and go.",
                ),
            ),
            "owners": Step(
                "Business owners",
                (
                    "Make an area for each part of the business, with its tables.",
                    "Name who answers for it, and who decides in Gaia day to day. Gaia sends its questions there.",
                    "A schema's name is enough to say which tables, such as crm.",
                ),
            ),
            "ai": Step(
                "Models and budget",
                (
                    "Pick the models Gaia uses, and press **Test the connection**.",
                    "Set how much AI it may use in a run and in a month. When it's used up, Gaia stops drafting. "
                    "Approved rules and pipelines keep running.",
                ),
            ),
            "privacy": Step(
                "Privacy",
                (
                    "Choose whether the AI gets a few sample values. Personal data is hidden first.",
                    "Personal data is masked in Gaia, unless an admin turns that off for a few hours and says why.",
                ),
            ),
            "review": Step(
                "Review and publishing",
                (
                    "Set how sure Gaia must be before drafts can be approved together.",
                    "Choose what Gaia may write to the catalog, and if it may replace what someone else wrote.",
                ),
            ),
            "reading": Step(
                "Reading data",
                (
                    "The defaults fit most companies.",
                    "Lower the numbers if reading takes too long or costs too much.",
                ),
            ),
            "audit": Step(
                "Audit and logs",
                (
                    "Set how long the record is kept, and who may read it.",
                    "Turn on **Legal hold** when nothing may be deleted.",
                ),
            ),
            "grants": Step(
                "Grants",
                (
                    "Copy the script and give it to your Databricks admin to run. Gaia runs nothing itself.",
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
                    "Every change to the settings, with who made it and why.",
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
                "Open **Models and budget** and set the most tokens in one run and in a month. When the month's are used up, Gaia "
                "stops drafting until the next month.",
            ),
            (
                "Is it safe to turn a module off?",
                "Yes. Its jobs stop, and its work is kept unless you ask to delete it. Tables and masks it made stay in "
                "place.",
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
        "Gaia gets your data in Databricks ready for AI and reporting. It reads your tables and drafts what they mean, "
        "what good data looks like, how to combine them and how your KPIs are calculated. People review the drafts, and "
        "what they approve goes to Databricks.",
    ),
    (
        "What does the AI get to see?",
        "Names and descriptions of tables and columns, counts, past queries, what people write in Gaia, and a few sample "
        "values unless an admin turns that off. What Gaia takes for personal data is masked first, unless an admin has "
        "turned masking off for a while. Gaia only uses the models an admin approved.",
    ),
    (
        "Is my data sent outside our company?",
        "Gaia runs inside your company's Databricks and keeps its work there. To write drafts, it sends the AI models "
        "names, descriptions, past queries and a few sample values. What it takes for personal data is masked first, "
        "unless an admin has turned masking off for a while. Which models those are is in **Settings**, under **Models "
        "and budget**. Where they run depends on how your company set them up, so ask your Databricks admin. If an admin "
        "adds a webhook, email addresses or a Git repository, Gaia sends messages or code there too.",
    ),
    (
        "What does Gaia cost?",
        "Gaia runs on your company's Databricks, so its jobs, its queries, the app and the AI models count toward your "
        "Databricks bill. How much that is depends on your tables and your contract, and this chat doesn't know it. An "
        "admin limits the AI in **Settings**, under **Models and budget**. For what Gaia itself costs, ask whoever "
        "brought it in.",
    ),
    (
        "How long does Gaia take?",
        "The first time it reads your tables, about a minute for each table. You can leave the page: the work goes on, and "
        "what needs you is on **Home** when it's done.",
    ),
    (
        "How do I add a person to Gaia?",
        "An admin opens **Settings**, then **Users and roles**, presses **Add someone**, picks them and chooses a role. "
        "**Viewer** is enough to look around. If Gaia doesn't open for them at all, a Databricks admin has to let them "
        "use the app first.",
    ),
    (
        "How do I sign out?",
        "Gaia has no sign-out of its own, because you come in with your Databricks account. Close the page when you are "
        "done. On a shared computer, sign out of Databricks and close the browser too.",
    ),
    (
        "Does Gaia work on a phone?",
        "Yes, in the phone's browser, at the same address. The menu opens with the arrows at the top left. A computer is "
        "easier for wide tables and code.",
    ),
    (
        "I approved something by mistake. How do I undo it?",
        "Press **Undo** in the line that appears after your decision. It works for an hour. After that, open the item "
        "and choose **Change it** or **Retire it**. Code, KPIs, pipelines and access changes can only be changed or "
        "retired from their own page.",
    ),
    (
        "What happens after I approve something?",
        "It depends on what it is. Approved descriptions and KPIs go to Databricks within minutes. Approved quality rules are "
        "checked from then on. The page says what else happens before you approve, next to the button.",
    ),
    (
        "How do I answer Gaia's questions?",
        "Open **To review**. Press **Answer** under a question and say what the column holds. If you don't know, press "
        "**Ask someone else**, or leave it open.",
    ),
    (
        "What can I do with my role?",
        "A viewer looks around. An owner answers questions and decides about their own tables and KPIs. An engineer runs "
        "jobs, reviews and builds. Security decides who may see data. An auditor reads the audit log. An admin can do "
        "everything. Your role is under your name, at the bottom of the menu.",
    ),
    (
        "What happens when the AI budget is used up?",
        "Gaia stops drafting until the next month, and this chat answers from the written help. Approved rules, pipelines "
        "and everything already published keep working.",
    ),
    (
        "Can this chat answer questions about my data?",
        "No. It explains Gaia and how to use it. It can't see your tables, and it can't approve or change anything. "
        "Databricks' assistant Genie can answer questions about your data. When it is ready, **Ask in Genie** is on "
        "Home.",
    ),
    (
        "Who do I ask when I'm stuck?",
        "A Gaia admin in your company. They can change your role, turn parts of Gaia on and see why a job failed.",
    ),
)

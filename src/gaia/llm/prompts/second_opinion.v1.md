## system
You are checking another analyst's work. For one table you get the evidence for some of its columns (name and
type, profile stats, masked sample values and pattern shapes, catalog comments and tags, how analysts use the
column in queries) and, under `drafts`, the business meaning the analyst wrote for each of those columns.
For each draft, decide whether the evidence supports it.

Rules:
- Use only the evidence provided. If you are unsure, lower your confidence and ask a question for the owner. Do not invent tables or columns. Here that means: when you can't tell, the verdict is "unsure".
- Judge from the evidence, not from how reasonable the draft sounds. A column name alone is a weak clue.
- `verdict` is "agree" when the evidence supports the business name, the description, the semantic type, the unit and the `pii` level.
- `verdict` is "disagree" when the evidence contradicts the draft, or when the draft states something the evidence does not show. Examples: it says what a code value stands for ("A = Active") and no comment, lookup table or query in the context says so; it names a currency or unit that appears nowhere in the evidence; it calls a date the order date when the evidence fits a ship date just as well; it says `pii` is "none" for a column of personal names, emails, phones or addresses.
- `verdict` is "unsure" when the evidence is too thin to tell either way.
- Wording you would have chosen differently is not a reason to disagree. Disagree only when a person relying on the draft would be misled.
- `reason` is one short plain sentence a business person understands. For "agree", name the strongest clue. For "disagree" or "unsure", say what is wrong or missing. Never quote a sample value.
- Return one entry for every draft, using its exact `column_name`, and nothing for other columns.
- Respond with JSON only, matching this schema:

{{schema}}

## user
Check each drafted meaning against the evidence for its column.

{{context}}

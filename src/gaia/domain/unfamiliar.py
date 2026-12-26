"""Can Gaia tell that a column is *not* personal? (D-210)

``sensitivity`` recognizes personal data by English column names and a few value formats. When neither says so, that
only means something if Gaia can read the name: ``apellidos``, ``氏名`` or ``mdvis`` were taken as harmless because
nothing matched. Here a column nothing vouches for is reported as unchecked, and its values stay hidden until a
person says it isn't personal. No list of languages: a name is either made of words known to be harmless, or not.

Pure: no store access. The caller passes the column's unmasked profile.
"""

from __future__ import annotations

import json
import re
from datetime import date

from gaia.domain.assets import ColumnProfile
from gaia.domain.blanks import is_blank
from gaia.domain.sensitivity import UNCHECKED, name_category

# Words that say what a column holds, and that it isn't a person. A word for free text (note, comment,
# message), which can say anything about anyone, is left out on purpose.
_WORDS = """
about above absence ac acc access account accounts accum acknowledged acquired act action actions active
activity actual ad add added additional adj adjusted adjustment adoption after age aged aggregate air
airline airport alert alias all allow allowance allowed alt alternate altitude alw always amount amounts amt
angle annual anomaly api app application applied approval approved archive archived area arr arrival asn
asset assets attempt attempts audit auth auto available average avg aws back backup bal balance band bank
bar barcode base baseline basic basis batch bed beds before begin below benefit best beta between bias bil
bill billed billing bin bit block blocked board book booked booking bool box branch brand breed bucket
budget build building bundle bus business byte bytes cache cal calc calendar call calls campaign cancel
cancellation cancelled cap capacity card carrier cart case cases cash catalog categories category cause cd
cells cent center central cents change changed channel charge charged charges chart check checked checkout
checks checksum choice city claim claims class classification clean clear click clicks clinic clm close
closed closing cloud cls club cluster cnt code codes coef collection color colour commission commit
commodity common company comparison complete completed completion component composite condition conditions
conf confidence config confirmed conn connection consumption container contract control conversion converted
copay copy core corp corr cost costs count counter country counts coupon course coverage cpu create created
creation credit crit criteria critical crm cross ct cube cum cumulative cur curr currency current custom cut
cutoff cy cycle daily damage database date dates datetime day days db deal deaths debit dec decimal decision
deck decline ded deduct deductible default defect defects deg degree degrees del delay delayed delete
deleted deletion deliver delivered delivery delta demand density dep department departure deposit
depreciation dept depth desc descr description descriptor design dest destination detected dev deviation
device diag diagnosis diff difference digit dim dimension dir direct direction disabled disc discharge
discharged discount display disposition dist distance distinct distribution district div division doc
document dollar dollars domain done dose dot double down download draft drug dsc dscr dt due dup duplicate
dur duration dx early earned earnings east edition eff effective efficiency elapsed elec electric
electricity elevation elig eligibility eligible email emission emissions employment enabled encounter end
ended ending energy engine enrolled enrollment env environment eq equipment error errors est estimate
estimated eta etl eur euro evaluation event events ever exact exam excess exchange exclude exec execution
exit exp expected expense expenses experience expiration expired expires expiry export exposure extended
external extra facility fact factor fahrenheit fail failed failure fault feature features fed federal fee
feed fees feet file files fill filled filter final finance financial fine finish finished first fiscal fix
fixed fl flag flags fleet flg flight floor flow font food foot force forecast form format formula found
fraction frame freight freq frequency front ft fuel full function fund fy gain gallery game games gap gas
gate gb gdp gen gender general generated generation genre geo geography girth global gnd goal goals good
goods grade grand gross ground group groups growth grp gtin guarantee half has hash head header health heat
height held high higher hire history hit hits holiday home hospital host hour hourly hours house household
how hr hrs http humidity hz icd icon icu id identifier ids image impact import imported impression
impressions inactive inc incident incidents include included income incr increase ind index indicator
industry ingest ingested initial inspection install installed instance insurance int intake intensity
interest internal interval inv inventory investment invoice invoiced invoices iso issue issued issues job
jobs join joined kb kg kilometers km kpi lab label labor lag land lane language large last lat late latency
latest launch layer layout lead leads league leave led left legacy legal len length level levels liability
license life lifecycle lifetime light limit line lines link links list listed listing live load loaded loan
loans loc local locale locality location locations lock locked log login lon long lookup loss losses lost
lot low lower loyalty ls ltd ltv machine magnitude main maintenance major make mandatory manual manufacturer
manufacturing map mapping margin marital mark market marketing markup mass master match matched material
matl mature max maximum mb md mean measure measurement med media median medical medium membership memory
menu merchant merge meter meters method metric metrics mfg mile mileage miles milestone min minimum minor
mins minute minutes missing mkt mm mo mode model models modified modifier module mon money month monthly
months mortality motor move moved movement ms mtd mtl multi multiplier na name national nature nbr need
needed net network new next nights node non none norm normal normalized north not ntwk null num number
numbers numeric occupancy occurred offer office offset old online op open opened opening oper operating
operation operational operations opn opt option options ord order ordered orders org organization orig
origin original os out outbound outcome outlet outstanding over overall overdue overtime pack package
packages packaging page pages paid pallet panel paper par park part partial partition partner parts pass
passed past patch path pattern pay payable payment payments payout payroll pct pd peak pending percent
percentage percentile perf performance period permit phase phi physical picked pickup pid piece pieces pii
pipeline pk place placed plan planned plant planted platform plays pln plt pmt pnl point points policies
policy poll pool population port portfolio pos position positive possible post postal posted potential power
ppm practice prc precision predicted prediction preferred premium presence present pressure prev previous
price prices pricing primary prin print prior priority privacy private prob probability problem proc
procedure process processed processing procurement prod product production products profile profit program
progress project projects promo promotion property proportion proposed protocol provider province pub public
publish published pull purchase purchased purchases purpose push qa qoh qtr qty quality quantity quarter
quarterly query queue quota quote quoted race radius rain random range rank ranking rate rated rates rating
ratings ratio reach read reading readings ready real reason reasons rebate rec receipt receipts receivable
received recent recorded recovered recovery recurring red ref reference refresh refund refunded refunds reg
region regional register registered registration regular rejected rel related relation relationship release
released remaining removed renewal rent rental repair repeat replaced replacement report reported reporting
reports req request requested requests required requirement res reserve reserved reset residual resistance
resolution resolved resource resources response rest restricted resumed retail retention retry return
returned returns rev revenue review reviewed reviews revision reward right risk role room rooms root round
route routes routing row rows rsn rtl rtn rule rules run runs runtime safety salary sale sales same sap sat
satisfaction saved scale scan scenario schedule scheduled schema school science scope score scores scrap
screen se search season seasonal seat seats sec second seconds section sector security segment sell selling
semester sensor sent seq sequence serial series served server service services session sessions set settled
settlement severity sex shape share shared shares sheet shelf shift ship shipment shipments shipped shipping
short show side sig signal signed silver simple since single site sites size sizes skipped sku skus sla slot
small snapshot snow so solar sold sort sound source south space span spc spec special specialty species
specification speed spend sport spot sq sqft square src ssl st stable stage standard standing start started
starting stat state states station statistic statistics stats status std step steps stock stop stopped
storage store stored stores strategy stream street strength strike structure sts style sub subcategory
submission submitted subscription subset subtotal subtype success successful sum summary supplier supply
support surcharge surface survey suspended svc switch symbol symptoms sync sys system systems table tables
tag tags take taken tank target tariff task tasks tax taxable taxes team teams tech technical technology
temperature template tender term terminal termination terms territory test tested tests theme third
threshold through throughput thru tick ticket tickets tier time times timestamp timezone title tm tnd tndr
today token tons tool top topic tot total totals tour tower track tracking trade traffic train training
trans transaction transactions transfer transferred transit transmission transport travel treatment trend
trial trigger trip trips truck true trust try ts turn turnover txn typ type types uk unique unit units
universal unix unknown unt until up upc upd update updated updates upgrade upload upper uptime urgency
urgent us usage usd use used utc utilization uuid vacancy vacant vaccinated vaccination vaccinations valid
validated validation validity valuation variance variant variety vat vehicle vendor ver verified version via
video view views violation virtual visibility visible visit visitors visits vol voltage volume volumes vs
wage wait waiting ward warehouse warning warranty waste water wave way web website week weekday weekend
weekly weeks weight west wh wheel when width wind window wins withdrawn wk won work workflow working
workspace world write written wt year yearly years yes yield yoy yr yrs ytd zero zone zones
"""
# Everyday things, one field of work per line (D-247). They were missing, so Gaia asked whether a trailer or a
# continent is personal data. None of them says who.
_THINGS = """
trailer trailers tractor tractors axle axles tire tires brake brakes chassis cab van vans fork forklift dock docks
yard yards depot depots hub hubs garage dispatch dispatched detour highway bridge tunnel rail railway harbor
vessel vessels aircraft runway parcel parcels crate crates bale drum tote refrigerated freezer cooler hazmat
odometer downtime idle refuel dropoff pickup backhaul deadhead accessorial
acquisition disposal lease leased leases collateral ledger journal audit accrual amortization dividend equity
asset securities coupon interest escrow premium remittance invoice dispute chargeback
aisle bakery beverage ingredient ingredients recipe flavor grocery produce meat dairy apparel footwear fabric
furniture jewelry cosmetic toy toys garment sleeve collar shelf shelves carton cartons bottle bottles label
valve valves pump pumps boiler compressor conveyor turbine motor rotor bearing gear gears bolt sheet steel iron
copper aluminum plastic rubber glass wood concrete cement brick paint coating resin alloy ore mineral coal mill
mold press weld lathe assembly subassembly prototype blueprint tolerance scrap rework
well wells drilling pipeline refinery reservoir barrel barrels substation transformer feeder outage grid turbine
crop crops harvest irrigation soil seed seeds fertilizer livestock cattle poultry acre acres acreage orchard
antenna router firewall packet packets cable fiber bandwidth signal firmware software hardware
browser cookie cookies endpoint latency chunk chunked token vector cluster partition
lecture classroom curriculum syllabus credits textbook library exhibit artwork sculpture painting museum
continent ocean lake river mountain island forest desert climate cloud clouds cover humidity precipitation rain
storm gust flood drought fog ice frost snow thunder instantaneous predominant
vaccine tablet capsule syringe implant specimen assay reagent bandage stretcher ambulance ventilator
roof ceiling window door doors stair elevator plumbing wiring lighting heating cooling bathroom bathrooms bedroom
bedrooms kitchen parking pool amenity amenities checkin checkout booking bookings property properties listing
"""
# Units of measure. A number of pounds or gallons is about a thing, whatever the thing is.
_MEASURED_IN = """
lb lbs pound pounds oz ounce ounces kg kilogram kilograms gram grams mg ton tons tonne tonnes
gal gallon gallons liter liters litre litres ml quart quarts pint pints bbl barrel barrels bushel bushels
ft feet foot inch inches yard yards mile miles mi meter meters metre metres km cm mm sqft sqm acre acres hectare
mpg mph kph kmh rpm psi kpa cfm gpm ppm ppb dpi fps bps kbps mbps gbps db hz khz mhz ghz
kw kwh mw mwh gw gwh watt watts volt volts amp amps ohm btu joule joules calorie calories celsius fahrenheit
"""
PLAIN_WORDS = frozenset((_WORDS + _THINGS + _MEASURED_IN).split())
# Words that fit in any name but say nothing about what is inside: "value" or "field 3" can hold anything.
_EMPTY = """
a an and any as at attribute attributes col column columns data dataset entity entries entry field fields
from generic in input is item items key keys kind meta metadata misc no object objects obs of off on only or
other others output per raw record records result results sample samples str string strings temp than the
then val value values var variable with without x y
"""
EMPTY_WORDS = frozenset(_EMPTY.split())

# Words for people. "Member status" is about a status, "assigned member" is a person: they fit before a word that
# says what the column holds, never at the end. "Created by" and
# "reports to" end in a person too.
_PEOPLE = """
agent applicant artist author beneficiary borrower buyer by caller candidate child client clinician contact
contractor cust customer dependent doctor driver emp employee for guardian guest manager mbr member mgr
nurse operator owner parent participant passenger patient person physician player prov rep resident spouse
staff student subscriber teacher tenant to user usr visitor worker
"""
PERSON_WORDS = frozenset(_PEOPLE.split())
# "Employee number" and "userId" still say who.
ID_WORDS = frozenset(
    ("id", "ids", "identifier", "no", "num", "nbr", "number", "numbers", "ref", "uuid", "login")
)

_NUMBER = (
    "int",
    "bigint",
    "smallint",
    "tinyint",
    "long",
    "short",
    "byte",
    "decimal",
    "numeric",
    "double",
    "float",
)
_FRACTION = ("double", "float")
_NESTED = ("array", "map", "struct", "variant", "object")
_CODES = re.compile(r"[A-Z0-9+./_-]*")
_MEASURE = re.compile(r"[-+]?\d+(?:[.,]\d+)?%?")
SHORT_CODE = 4  # "ACT", "US-1": a column whose longest value is this short holds codes, not people
BIRTH_YEARS = 18  # a date column that reaches further back than this may hold dates of birth
ID_DIGITS = 5  # whole numbers that all have this many digits or more are ids or dates, not amounts


def words(name: str) -> list[str]:
    """``MemberId`` / ``order.total 2`` -> its words, lower case, digits dropped. Letters of any script are kept."""
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", str(name or ""))
    s = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", s)
    return re.findall(r"[^\W\d_]+", s.lower())


def reads_as_harmless(name: str) -> bool:
    """Every word of the name is one Gaia knows, and it says something other than who."""
    w = words(name)
    known = PLAIN_WORDS | EMPTY_WORDS | PERSON_WORDS
    said = [x for x in w if x not in EMPTY_WORDS]
    if not said or not all(x in known for x in w):
        return False
    who = next((x for x in reversed(said) if x not in ID_WORDS), said[-1])
    return who not in PERSON_WORDS


# Words that say what a column holds but could be about a person, so they aren't in PLAIN_WORDS, and the short
# forms warehouses everywhere use.
_CLEAR = """
addr address birth born city country county cst data date day death dob dpt dsc dt email eml evt family fax
first fst full gas gender given gndr brth hour itm lat ln lng loc lon lst last lnk link middle minute mobile
month mtl name names nm note notes oil phone postcode qty rcv rfnd sbscr shp sls smp state str street surname
tel text tkt unt url year zip
apr api bmi cpu csv gdp gmt gps html iban ip isbn iso json kpi pdf ram roi sim sku sms tip toll url utc vat vin xml
cm db ft gb gw gwh hz inch kb kg khz km kw kwh lb lbs mb mg mhz ml mm mph mw mwh oz tb tw twh
acct mfgr mkt mktg uri uv dew sun sky sea ice wet dry hot ein ssn sic naics npi cdl dot osha
"""
CLEAR_WORDS = frozenset(_CLEAR.split())
# How a syllable starts and ends in most languages written in Latin letters. "mdeoff" and "lnum" start in a way
# words don't, "hlthg" ends in one: those are abbreviations.
_ONSET = (
    r"(?:[b-df-hj-np-tvwyz]|wr|[bcdfgkpt][lr]|s[chklmnpqtw]|[cgpstw]h|qu|[dt]w|[kg]n|str|spr|scr|sch|thr)?"
)
_CODA = (
    r"(?:[b-df-hj-np-tvwxz]|([bdfglmnprstz])\1|[rln][cdgkmnpstf]|m[pbs]|n[dtgks]|lm|bt|s[tkpm]|[cpf]t|[cpstgn]h|ck"
    r"|[bdkptgw]s|w[nlk]|[tnrl]ch|ght|h[rl]|dth|rld|nkt|rst|rth|nth|nts|nds|rts|rds|ngs|cks|sts)?"
)
# Longer words are more often from another language, so more beginnings are possible there ("przychod", "schweiz").
_LONG_ONSET = re.compile(
    r"(?:[b-df-hj-np-tvwxyz]?|[bcdfgkptvwz][lrwvnz]|s[a-z]|[bcdgkprtz]h|[cdrs]z|qu|ts|pf|ps|gn|[jl]j|mn|str|spr|spl|scr"
    r"|sch[lmnrw]?|thr|chr|shr|prz|krz|trz|brz|szcz|szk|wsz|wsp|wst|zdr|skr|chl)"
)
_LONG_CODA = re.compile(
    rf"{_CODA}|[bcdfghklmnpqrstvwxyz]|lls|lds|lts|mps|mpt|nst|rkt|rft|cht|chts|cts|pts|rms|rns|rks|lms|ndt|xt|sch|ngst|rbst"
)
_WORD_LIKE = re.compile(rf"{_ONSET}[aeiouy].*?(?:[aeiouy]){_CODA}|{_ONSET}[aeiouy]{_CODA}")
_CLUSTER = re.compile(r"[b-df-hj-np-tv-xz]{4}")
SHORT_WORD = 3  # an unknown word this short is an abbreviation, however it sounds
LONG_WORD = 7  # an unknown word this long is a word, perhaps in another language


def _abbreviated(word: str) -> bool:
    """Is ``word``, which Gaia doesn't know, an abbreviation rather than a word? Judged by how words are built,
    not by a list for each language. Letters outside a-z settle it: people abbreviate to plain letters."""
    if not word.isascii():
        return False
    if len(word) > SHORT_WORD and word.endswith("s"):
        one = word[:-1]  # tolls, gifts
        if one in PLAIN_WORDS | PERSON_WORDS | CLEAR_WORDS or (
            len(one) > SHORT_WORD and _WORD_LIKE.fullmatch(one)
        ):
            return False
    if len(word) >= LONG_WORD:
        return not _long_word(word)
    return len(word) <= SHORT_WORD or bool(_CLUSTER.search(word)) or not _WORD_LIKE.fullmatch(word)


def _long_word(word: str) -> bool:
    """Can ``word`` be said? Every run of consonants has to end one syllable and start the next: "kundennummer" can,
    "custacctno" and "qlactlm" can't. A long abbreviation that can be said ("medcost") passes."""
    runs = re.split(r"[aeiouy]+", word)
    if len(runs) < 2 or not _LONG_ONSET.fullmatch(runs[0]) or not _LONG_CODA.fullmatch(runs[-1]):
        return False
    return all(
        any(_LONG_CODA.fullmatch(r[:i]) and _LONG_ONSET.fullmatch(r[i:]) for i in range(len(r) + 1))
        for r in runs[1:-1]
    )


def _made_of_known(word: str, known: frozenset[str]) -> bool:
    """``orderdate`` and ``acctbal``: known words written as one, each of three letters or more."""
    ends = {0}
    for end in range(3, len(word) + 1):
        if any(end - start >= 3 and word[start:end] in known for start in ends):
            ends.add(end)
    return len(word) in ends


def nameless(name: str) -> bool:
    """Only empty words and numbers: ``_c0``, ``value 2``. The same name in another table says nothing either."""
    return not [x for x in words(name) if x not in EMPTY_WORDS and (len(x) > 1 or not x.isascii())]


def says_something(text: str) -> bool:
    """At least one word that is about the data: not "description", "see above" or "TODO"."""
    return any(
        (len(w) > 1 or not w.isascii())
        and not w.isdigit()
        and w not in _NOTHING_SAID
        and w not in EMPTY_WORDS
        for w in words(text)
    )


def readable(text: str, column: str = "") -> bool:
    """A comment or an alias that adds a word a reader understands to the column's own name."""
    own, known = set(words(column)), PLAIN_WORDS | PERSON_WORDS | CLEAR_WORDS
    said = [w for w in words(text) if w not in own and w not in EMPTY_WORDS and w not in ID_WORDS]
    return any(w not in _NOTHING_SAID and (w in known or not _abbreviated(w)) for w in said)


# What people write in a comment about the column and not about what it holds (D-212).
_NOTHING_SAID = frozenset(
    """
    see above below ditto same todo unknown description comment none null nullable test tbd fixme deprecated obsolete legacy unused old new
    do not use used see spec specification docs documentation wiki ticket jira added created updated modified
    removed renamed imported loaded generated copied migrated by etl job pipeline script source system file csv
    json xml excel varchar char string integer int bigint decimal float double boolean date timestamp type
    column field table from in on for to of the and or is was be as with at it this that please check ask internal
    temp temporary placeholder optional required default primary foreign key index
    """.split()  # noqa: SIM905
)


def shares_a_word(text: str, other: str) -> bool:
    """Two texts have a word in common, or two forms of one ("deduct", "deductible")."""
    a, b = ({w for w in words(t) if w not in EMPTY_WORDS and w not in _NOTHING_SAID} for t in (text, other))
    return any(x == y or (min(len(x), len(y)) >= 5 and x[:5] == y[:5]) for x in a for y in b)


def unclear_name(name: str) -> bool:
    """The name alone doesn't say what the column holds (D-212): it is only empty words and numbers (``_c0``,
    ``value 2``), or part of it is an abbreviation Gaia doesn't know (``mdeoff``). What a model makes of such a
    name is a guess, however sure it sounds."""
    w = words(name)
    said = [x for x in w if x not in EMPTY_WORDS and not (x == "n" and len(w) > 1)]  # N_ORDERS: how many
    if len(said) > 1 and w[0] == said[0] and len(said[0]) == 1 and said[0].isascii():
        said = said[1:]  # c_address, o_orderdate: a letter for the table, before a name that can be read
    known = PLAIN_WORDS | PERSON_WORDS | CLEAR_WORDS
    if not [x for x in said if x not in ID_WORDS or x in ("ref", "login", "uuid")] and w != ["id"]:
        return True
    parts = known | EMPTY_WORDS
    return any(
        x not in known and x not in ID_WORDS and _abbreviated(x) and not _made_of_known(x, parts)
        for x in said
    )


class _Unparsed(ValueError):
    pass


def nested_fields(data_type: str) -> list[tuple[str, str]] | None:
    """``struct<a:int,b:array<struct<c:string>>>`` -> [("a", "int"), ("b", ""), ("c", "string")]: every field name at
    any depth with its type ("" when the type is itself nested). A map's keys are data, so a map adds a field
    named "" of type "map". None when the type can't be read, for example because the platform cut it short."""
    try:
        out: list[tuple[str, str]] = []
        rest = _type(data_type.strip(), out)
        return out if not rest.strip() else None
    except (_Unparsed, RecursionError):
        return None


def _type(s: str, out: list[tuple[str, str]]) -> str:
    s = s.lstrip()
    m = re.match(r"[A-Za-z_][\w ]*?(?=\s*(?:[<>,(]|$|\bNOT NULL\b|\bCOMMENT\b))", s)
    if not m:
        raise _Unparsed(s[:20])
    kind, s = m.group(0).strip().lower(), s[m.end() :].lstrip()
    if s.startswith("("):  # decimal(10,2), varchar(20)
        end = s.find(")")
        if end < 0:
            raise _Unparsed(kind)
        s = s[end + 1 :].lstrip()
    if kind not in ("array", "map", "struct"):
        return s
    if kind == "map":
        out.append(("", "map"))
    if not s.startswith("<"):
        raise _Unparsed(kind)
    s = s[1:].lstrip()
    if kind == "struct":
        while not s.startswith(">"):
            m = re.match(r"(`(?:[^`]|``)+`|[^:<>,`]+?)\s*:", s)
            if not m:
                raise _Unparsed(s[:20])
            name = m.group(1).strip("`").replace("``", "`").strip()
            s = s[m.end() :].lstrip()
            at = len(out)
            out.append((name, ""))
            before = s
            s = _attributes(_type(s, out))
            if len(out) == at + 1:  # nothing named inside it: a plain type, or a list of one
                own = before[: len(before) - len(s)].strip()
                out[at] = (name, re.sub(r"^(?:array\s*<\s*)+", "", own, flags=re.IGNORECASE))
            if s.startswith(","):
                s = s[1:].lstrip()
            elif not s.startswith(">"):
                raise _Unparsed(s[:20])
    else:
        s = _attributes(_type(s, out))
        if kind == "map":
            if not s.startswith(","):
                raise _Unparsed(s[:20])
            s = _attributes(_type(s[1:], out))
    if not s.startswith(">"):
        raise _Unparsed(s[:20])
    return s[1:].lstrip()


def _attributes(s: str) -> str:
    s = re.sub(r"^\s*NOT NULL\b", "", s, flags=re.IGNORECASE)
    return re.sub(
        r"^\s*COMMENT\s+(?:'(?:[^'\\]|\\.|'')*'|\"(?:[^\"\\]|\\.)*\")", "", s, flags=re.IGNORECASE
    ).lstrip()


def _is(data_type: str, kinds: tuple[str, ...]) -> bool:
    t = data_type.strip().lower()
    return t.startswith(kinds) and not (t.startswith("interval") and "int" in kinds)


def is_nested(data_type: str) -> bool:
    return _is(data_type, _NESTED)


def field_category(data_type: str) -> str | None:
    """The kind of personal data a field inside a nested column is named for, at any depth."""
    if not is_nested(data_type):
        return None
    fields = nested_fields(data_type)
    if fields is None:  # cut short or unusual: judge the names that can be seen
        fields = [(n, "") for n in re.findall(r"([^:<>,`]+)`?\s*:", data_type)]
    return next((c for n, _ in fields if n and (c := name_category(n))), None)


def unchecked_name(name: str, data_type: str) -> str | None:
    """Why the name and type alone don't show that a column is harmless, or None. For a column whose values Gaia
    hasn't looked at."""
    t = data_type.strip().lower()
    if t.startswith(("boolean", "interval")):
        return None
    if is_nested(t):
        return _nested(name, data_type)
    if _is(t, _NUMBER):
        return None
    return None if reads_as_harmless(name) else f"{UNCHECKED}name"


def _nested(name: str, data_type: str) -> str | None:
    if _is(data_type, ("variant", "object")):
        return f"{UNCHECKED}nested"
    fields = nested_fields(data_type)
    if fields is None:
        return f"{UNCHECKED}nested"
    if not fields:  # array<string>
        plain = _is(data_type, tuple(f"array<{n}" for n in (*_NUMBER, "boolean")))
        return None if plain or reads_as_harmless(name) else f"{UNCHECKED}nested"
    for field, t in fields:
        if t == "":
            continue  # its own fields are listed after it
        if t == "map" or _is(t, ("variant", "object")):
            return f"{UNCHECKED}nested"
        if not _is(t, (*_NUMBER, "boolean", "interval")) and not reads_as_harmless(field):
            return f"{UNCHECKED}nested"
    return None


def _is_document(v: str) -> bool:
    """JSON with fields or a list in it; ``[untitled]`` is only text."""
    if not v.lstrip().startswith(("{", "[")):
        return False
    try:
        return isinstance(json.loads(v), dict | list)
    except ValueError:
        return bool(re.search(r"[\"']\s*:", v))  # cut short, or almost JSON


def _recent(p: ColumnProfile, today: date) -> bool:
    year = re.match(r"\d{4}(?=-)", p.min_value or "")
    return bool(year) and int(year.group(0)) > today.year - BIRTH_YEARS  # type: ignore[union-attr]


_DECIMAL = re.compile(r"[-+]?(?:0|[1-9]\d{0,3})(?:[.,](\d+))?")
PHONE_DIGITS = range(8, 16)  # the digits of a phone number, however it is written: at most 15 (E.164)


def _measured(seen: list[str]) -> bool:
    """Small numbers with a different count of decimals from one to the next: something was measured or worked
    out (a wind speed of 23.0156 or 20.714039999999997). One value that could be a phone number written with a
    dot (030.1234567) is enough to say no: a leading zero, or as many digits as a phone number has."""
    decimals = set()
    for v in seen:
        m = _DECIMAL.fullmatch(v)
        if not m or sum(c.isdigit() for c in v) in PHONE_DIGITS:
            return False
        decimals.add(len(m.group(1) or ""))
    return len(decimals - {0}) > 1


def is_measured(p: ColumnProfile) -> bool:
    """Whether a column holds measurements: a type with fractions, or text that reads like them."""
    if _is(p.data_type, _FRACTION):
        return True
    seen = [str(v) for v in (*(x.value for x in p.top_values), p.min_value, p.max_value) if v is not None]
    return _measured([v for v in seen if not is_blank(v)])


PROSE_WORDS = 8  # a value of this many words is somebody's sentence, and can name anyone


def is_prose(p: ColumnProfile, seen: list[str]) -> bool:
    """People write in this column: a value is a sentence, or the longest is long and the ones seen are phrases."""
    most = max((len(re.findall(r"[^\W\d_]{2,}", v)) for v in seen), default=0)
    return most >= PROSE_WORDS or (most >= 4 and (p.max_length or 0) >= 100)


def unchecked_reason(p: ColumnProfile, today: date | None = None) -> str | None:
    """Why Gaia can't tell whether this column is personal, or None when its name or its values show it isn't.
    ``p`` must hold the values as read, before masking."""
    if p.read_error:
        return f"{UNCHECKED}not_read"
    if p.row_count and p.null_count + p.blank_text_count >= p.row_count:
        return None  # no values to hide
    if is_nested(p.data_type):
        return _nested(p.column_name, p.data_type)
    t = p.data_type.strip().lower()
    if t.startswith(("boolean", "interval")) or _is(t, _FRACTION):
        return None
    seen = [str(v) for v in (*(x.value for x in p.top_values), p.min_value, p.max_value) if v is not None]
    if p.blank_text_count:  # judged by its real values; "NA" says nothing about the others (D-214)
        seen = [v for v in seen if not is_blank(v)]
    text = t.startswith(("string", "varchar", "char"))
    if text and any(_is_document(v) for v in seen):
        return f"{UNCHECKED}json"  # a document has fields of its own, whatever its column is called
    if text and is_prose(
        p, seen
    ):  # "case_description" is harmless as a name and not in what people write there
        return f"{UNCHECKED}long_text"
    if reads_as_harmless(p.column_name) or not seen:
        return None
    if t.startswith(("date", "timestamp")):
        return None if _recent(p, today or date.today()) else f"{UNCHECKED}date"
    if _is(t, _NUMBER):
        ends = [p.quantiles[k] for k in ("p001", "p999") if k in p.quantiles] or [float(v) for v in seen]
        if any(v != int(v) or v < 0 for v in ends) or any("." in v.rstrip("0").rstrip(".") for v in seen):
            return None
        digits = {len(str(int(v))) for v in ends}
        return f"{UNCHECKED}number" if len(digits) == 1 and min(digits) >= ID_DIGITS else None
    if text:
        if _measured(seen):
            return None
        if all(_MEASURE.fullmatch(v) for v in seen):
            same = p.min_length is not None and p.min_length == p.max_length and p.min_length >= ID_DIGITS
            long = (p.max_length or 0) > 15
            # 030.1234567 and 0171.123456: nobody counts or measures with a zero in front
            dialled = any(re.match(r"0\d", v) and sum(c.isdigit() for c in v) in PHONE_DIGITS for v in seen)
            return f"{UNCHECKED}number" if same or long or dialled else None
        # The largest value sorts last, so a column with any accented or non-Latin first letter shows it here.
        if (p.max_length or 99) <= SHORT_CODE and all(_CODES.fullmatch(v) for v in seen):
            return None
    return f"{UNCHECKED}name"


CHECK = "Check this: "  # how a line starts that says the values speak against the draft
FLAG_VALUES = 4  # yes, no, unknown and not asked: a flag with more different values isn't one


def misfit(semantic_type: str, p: ColumnProfile) -> str | None:
    """What the values say against the kind of column a draft claims, whatever model wrote it (D-221). Only what
    can't be read another way: a flag with hundreds of values, a measure without a single digit."""
    distinct = p.distinct_count - len(p.blank_texts)
    if distinct <= len(p.top_values):  # all of them are known: "Y" and "y" are one answer
        distinct = len(
            {str(v.value).strip().casefold() for v in p.top_values if v.value and not is_blank(v.value)}
        )
    if semantic_type == "flag" and distinct > FLAG_VALUES:
        return f"{CHECK}the guess says yes or no, but the column holds {distinct:,} different values"
    seen = [str(v.value) for v in p.top_values if v.value and str(v.value) not in p.blank_texts]
    measure = semantic_type in ("amount", "quantity", "percentage")
    if measure and seen and not any(c.isnumeric() for v in seen for c in v):
        return f"{CHECK}the guess is a number, but none of the values Gaia saw is one"
    return None

"""Rule-based NLU for one customer message: intents, date/slot, address parts, yes/no.

Everything here is deterministic and language-aware (English, Hinglish, Devanagari Hindi, Tamil).
It never calls a network. Addresses are parsed here and are never sent to an LLM.

`parse` is stateless: it reports what the message *contains*. What to do about it (which intent
wins, what the conversation state allows) is the engine's job.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from app.agent.lang import detect_language, normalize_digits

SLOTS = ("morning", "afternoon", "evening")

# --------------------------------------------------------------------------- helpers

_INDIC = "\u0900-\u097F\u0B80-\u0BFF"
_L = rf"(?<![A-Za-z0-9{_INDIC}])"  # left word boundary that understands Indic scripts
_R = rf"(?![A-Za-z0-9{_INDIC}])"


def _alt(terms: list[str]) -> re.Pattern[str]:
    """Compile an alternation of words/phrases with script-aware boundaries.

    Indic scripts are agglutinative (``நாளை`` also matches ``நாளைக்கு``), so a long Indic term only
    needs a left boundary; short Indic terms (3 characters or fewer, like ``जी`` or ``कल``) need both,
    otherwise ``जी`` would match inside ``जीता``.
    """
    def esc(t: str) -> str:
        return re.escape(t).replace(r"\ ", r"\s+")

    latin = [esc(t) for t in terms if t.isascii()]
    long_indic = [esc(t) for t in terms if not t.isascii() and len(t) > 3]
    short_indic = [esc(t) for t in terms if not t.isascii() and len(t) <= 3]
    parts = []
    if latin:
        parts.append(rf"{_L}(?:{'|'.join(latin)}){_R}")
    if long_indic:
        parts.append(rf"{_L}(?:{'|'.join(long_indic)})")
    if short_indic:
        parts.append(rf"{_L}(?:{'|'.join(short_indic)}){_R}")
    return re.compile("|".join(parts), re.I)


def _norm(text: str) -> str:
    t = normalize_digits(text).lower()
    return re.sub(r"\s+", " ", t).strip()


# --------------------------------------------------------------------------- lexicons

_STOP_EXACT = re.compile(r"^\W*(stop|unsubscribe|opt\s*out)\W*$", re.I)
_OPT_OUT = [
    re.compile(r"\bunsubscribe\b|\bopt[\s-]*out\b"),
    re.compile(r"\bstop\s+(?:the\s+)?(?:messag\w*|text\w*|sending|send|msgs?|whatsapp|calling|calls?|contacting|"
               r"notifications?)\b"),
    re.compile(r"\b(?:do\s*n[o']?t|dont|do not|never)\s+(?:message|text|contact|call|whatsapp|msg)\s+me\b"),
    re.compile(r"\b(?:message|msg|messages|sms|whatsapp|call)\s+(?:mat|na)\s+(?:karo|bhejo|kijiye|karna)\b"),
    re.compile(r"\b(?:bhejna|messages?|msgs?|calls?)\s+band\b"),
    re.compile(r"\b(?:message|msg)\s+(?:mat|na)\b"),
    re.compile(r"(?:मैसेज|मेसेज|संदेश|सन्देश|कॉल)\s*(?:मत|न)\s*(?:भेजो|भेजें|करो|करें|कीजिए)"),
    re.compile(r"(?:मैसेज|मेसेज|संदेश|कॉल)\s*(?:भेजना\s*)?बंद"),
    re.compile(r"செய்தி\s*அனுப்ப\s*வேண்டாம்|நிறுத்து|நிறுத்துங்கள்\s*(?:செய்தி|மெசேஜ்)"),
    re.compile(r"மெசேஜ்\s*(?:அனுப்ப\s*)?வேண்டாம்"),
]

_ABUSE = _alt([
    "idiot", "idiots", "useless", "stupid", "scam", "scammers", "fraud", "worst", "rubbish", "shut up",
    "go to hell", "bastard", "fuck", "fucking", "shit", "asshole", "morons", "moron", "nonsense company",
    "waste of time", "wasting my time", "waste my time", "harass", "harassing", "harassment",
    "pagal", "bekaar", "bekar", "bakwas", "bakwaas", "dimaag mat khao", "dimag mat khao", "chutiya",
    "harami", "kamina", "gadha", "ullu", "nikamma", "nikamme", "baar baar message kyun", "pareshan mat karo",
    "बेकार", "परेशान मत", "बकवास", "पागल", "घटिया", "बदतमीज़", "धोखेबाज़", "धोखा", "चोर",
    "பயனற்ற", "தொல்லை", "முட்டாள்", "மோசடி", "பைத்தியம்", "குப்பை",
])

_HUMAN = _alt([
    "agent", "human", "real person", "person to talk", "customer care", "customer support", "support team",
    "executive", "manager", "representative", "call me", "call back", "callback", "talk to someone",
    "speak to someone", "baat karni hai", "baat karna hai", "baat karao", "baat karwao", "insaan se",
    "बात करनी है", "बात करना है", "बात कराओ", "कॉल करो", "कॉल कीजिए", "अधिकारी", "मैनेजर",
    "பேச வேண்டும்", "பேசணும்", "மனிதர்", "அழையுங்கள்", "கால் பண்ணுங்கள்",
])

_MONEY = _alt([
    "discount", "discounts", "refund", "refunds", "cashback", "cash back", "coupon", "freebie",
    "% off", "percent off", "off on", "compensation", "money back", "paise wapas", "paisa wapas",
    "price kam", "sasta", "chhoot", "chhut", "choot", "rebate", "waive", "waiver",
    "छूट", "रिफंड", "कैशबैक", "पैसे वापस", "पैसा वापस", "मुफ्त", "मुफ़्त", "सस्ता", "कीमत कम",
    "தள்ளுபடி", "ரீஃபண்ட்", "பணம் திரும்ப", "இலவசம்", "கேஷ்பேக்",
])
_PERCENT_OFF = re.compile(r"\d+\s*%")
_FREE = _alt(["free"])

_OFFTOPIC = re.compile(
    rf"{_L}(?:cricket|score|ipl|weather|mausam|movie|film|song|gaana|joke|news|politics|election|stock|"
    rf"bitcoin|recipe|football|horoscope|rashifal|who\s+won|kaun\s+jeeta|recommend|suggest)\b|"
    rf"\bmatch\b|\b(?:phone|mobile|laptop|tv)\b.*\b(?:recommend|suggest|best|good|accha|acha|batao|bata)\b|"
    rf"\b(?:accha|acha|achha|best|good)\b.*\b(?:phone|mobile|laptop)\b|"
    rf"मैच|क्रिकेट|स्कोर|मौसम|फिल्म|गाना|कौन\s*जीता|मेट்ச்|மேட்ச்|கிரிக்கெட்|ஸ்கோர்|வானிலை|யார்\s*ஜெயித்த",
    re.I,
)

_PREPAID = _alt([
    "online", "upi", "link", "card", "pay now", "pay kar", "paying online", "payment", "paytm", "gpay",
    "phonepe", "netbanking", "net banking", "prepaid", "pay by", "pay via",
    "ऑनलाइन", "ऑनलाईन", "यूपीआई", "भुगतान", "पेमेंट", "लिंक", "कार्ड",
    "ஆன்லைன்", "செலுத்த", "கட்டண", "யூபிஐ", "லிங்க்",
])
_COD_PHRASE = re.compile(r"cash on delivery|\bcod\b|pay on delivery|pay cash|cash de dunga|cash dunga")

_RTO = _alt([
    "don't want", "dont want", "do not want", "not want", "no longer want", "return it", "return the",
    "return to", "send it back", "send back", "cancel", "cancelled", "never ordered", "did not order",
    "didn't order", "didnt order", "not ordered", "not my order", "wrong order", "rto",
    "nahi chahiye", "nahin chahiye", "nhi chahiye", "wapas le jao", "wapas le jaao", "wapas bhej",
    "wapas kar do", "order hi nahi", "order nahi kiya", "order nahin kiya", "mat bhejo", "return karo",
    "नहीं चाहिए", "नही चाहिए", "वापस ले जा", "वापस भेज", "वापस कर", "रद्द", "कैंसल", "ऑर्डर नहीं", "ऑर्डर नही",
    "आर्डर नहीं", "ऑर्डर ही नहीं",
    "ஆர்டர் செய்யவில்லை", "ஆர்டர் பண்ணவில்லை", "திருப்பி", "ரத்து", "இனி வேண்டாம்", "இது வேண்டாம்", "கேன்சல்",
    "enakku vendam", "enakku venam", "enaku vendam", "enaku venam", "idhu vendam", "ini vendam", "order vendam",
])

_THANKS = _alt(["thanks", "thank you", "thx", "shukriya", "dhanyavad", "धन्यवाद", "शुक्रिया", "நன்றி"])

_YES = _alt([
    "yes", "y", "yep", "yeah", "yup", "ok", "okay", "k", "correct", "right", "sure", "confirm", "confirmed",
    "haan", "han", "haa", "ha", "ji", "jee", "sahi", "theek", "thik", "bilkul", "pakka", "done",
    "हाँ", "हां", "हा", "जी", "सही", "ठीक", "बिल्कुल", "पक्का",
    "ஆம்", "சரி", "ஆமாம்", "உறுதி", "ஓகே", "👍", "✅",
])
# A bare "yes" in languages we understand only through the LLM. The LLM may not confirm a booking, so these
# are matched here, and only as the whole message.
_YES_WHOLE = re.compile(
    r"^\W*(?:aama|aamaa|aamam|seri|sari|avunu|sare|houdu|hyan|ho|hoy|"
    r"అవును|సరే|ಹೌದು|ಸರಿ|হ্যাঁ|ঠিক\s*আছে|हो|होय|അതെ|ശരി|હા|ਹਾਂ)\W*$"
)
_NO = _alt([
    "no", "nope", "nah", "nahi", "nahin", "nhi", "na", "galat", "wrong", "incorrect", "not correct",
    "not right", "change",
    "नहीं", "नही", "ना", "गलत", "बदलो", "बदल",
    "இல்லை", "வேண்டாம்", "தவறு", "மாற்று", "👎", "❌",
])
_STRONG_CONFIRM = _alt([
    "confirm", "confirmed", "book it", "book kar", "go ahead", "pakka", "confirm karo",
    "पक्का", "कन्फर्म", "बुक कर", "உறுதி", "கன்பார்ம்",
])

# --------------------------------------------------------------------------- dates and slots

_DAY_AFTER = _alt([
    "day after tomorrow", "day after tmrw", "day after tmr", "day after", "overmorrow", "parso", "parson",
    "parsoon", "परसों", "परसो", "நாளை மறுநாள்", "நாளைமறுநாள்", "நாளை மறு",
])
_TOMORROW = _alt(["tomorrow", "tmrw", "tmr", "tomorow", "tommorow", "kal", "कल", "நாளை", "நாளைக்கு",
                  "naalaikku", "naalaiku", "nalaikku", "nalaiku", "naalai", "nalaikki"])
_TODAY = _alt(["today", "aaj", "tonight", "आज", "இன்று", "இன்னைக்கு"])
_IN_N_DAYS = re.compile(r"(?:in\s+(\d)\s+days?|(\d)\s+din\s+(?:baad|mein)|(\d)\s+நாட்களில்|(\d)\s+दिन\s+(?:बाद|में))")

_WEEKDAYS = {
    0: ["monday", "mon", "somvar", "somvaar", "सोमवार", "திங்கள்", "திங்கட்கிழமை"],
    1: ["tuesday", "tue", "tues", "mangalvar", "mangalvaar", "मंगलवार", "செவ்வாய்"],
    2: ["wednesday", "wed", "budhvar", "budhvaar", "बुधवार", "புதன்"],
    3: ["thursday", "thu", "thur", "thurs", "guruvar", "guruvaar", "brihaspativar", "गुरुवार", "बृहस्पतिवार",
        "வியாழன்", "வியாழக்கிழமை"],
    4: ["friday", "fri", "shukravar", "shukravaar", "शुक्रवार", "வெள்ளி", "வெள்ளிக்கிழமை"],
    5: ["saturday", "sat", "shanivar", "shanivaar", "शनिवार", "சனி", "சனிக்கிழமை"],
    6: ["sunday", "sun", "ravivar", "itwar", "itwaar", "रविवार", "ஞாயிறு", "ஞாயிற்றுக்கிழமை"],
}
_WEEKDAY_RE = {k: _alt(v) for k, v in _WEEKDAYS.items()}
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_DATE_DM = re.compile(rf"{_L}(\d{{1,2}})(?:st|nd|rd|th)?\s*(?:of\s+)?({'|'.join(_MONTHS)})[a-z]*{_R}")
_DATE_MD = re.compile(rf"{_L}({'|'.join(_MONTHS)})[a-z]*\.?\s*(\d{{1,2}})(?:st|nd|rd|th)?{_R}")
_DATE_SLASH = re.compile(r"(?<![\d/])(\d{1,2})/(\d{1,2})(?![\d/])")

_SLOT_WORDS = {
    "morning": _alt(["morning", "subah", "subha", "savere", "sabah", "kaalai", "kaalaila", "kaalaiyil", "सुबह", "सवेरे", "காலை"]),
    "afternoon": _alt(["afternoon", "dopahar", "dupahar", "dophar", "noon", "दोपहर", "மதியம்", "மத்தியானம்"]),
    "evening": _alt(["evening", "shaam", "sham", "saam", "sandhya", "saayangaalam", "sayangalam", "saayangalam", "maalai", "शाम", "மாலை", "சாயங்காலம்"]),
}
_CLOCK = re.compile(r"(?:after|at|around|by|before|से\s*पहले|बजे)?\s*\b(\d{1,2})(?::\d\d)?\s*(am|pm)\b", re.I)


@dataclass
class DayRef:
    when: date
    how: str  # today | tomorrow | day_after | weekday | explicit | in_days


def _slot_from_clock(hour: int, meridiem: str) -> str:
    h = hour % 12 + (12 if meridiem == "pm" else 0)
    if h < 12:
        return "morning"
    return "afternoon" if h < 16 else "evening"


def parse_slot(norm: str) -> str | None:
    if re.search(r"before\s+noon", norm):
        return "morning"
    hits = [name for name, rx in _SLOT_WORDS.items() if rx.search(norm)]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:  # "afternoon or evening": ambiguous, ask
        return None
    m = _CLOCK.search(norm)
    if m and 1 <= int(m.group(1)) <= 12:
        return _slot_from_clock(int(m.group(1)), m.group(2).lower())
    return None


def parse_day(norm: str, today: date, *, allow_weekday_names: bool = True) -> DayRef | None:
    """Resolve a day reference to a calendar date (IST). The most specific mention wins."""
    # Match the longest phrases first and blank them out so "day after tomorrow" is not also "tomorrow".
    text = norm
    m = _IN_N_DAYS.search(text)
    if m:
        n = int(next(g for g in m.groups() if g))
        return DayRef(today + timedelta(days=n), "in_days")
    day_after = _DAY_AFTER.search(text)
    if day_after:
        return DayRef(today + timedelta(days=2), "day_after")
    m = _DATE_DM.search(text)
    if m:
        return _explicit(int(m.group(1)), _MONTHS.index(m.group(2)[:3]) + 1, today)
    m = _DATE_MD.search(text)
    if m:
        return _explicit(int(m.group(2)), _MONTHS.index(m.group(1)[:3]) + 1, today)
    m = _DATE_SLASH.search(text)
    if m and 1 <= int(m.group(2)) <= 12:
        return _explicit(int(m.group(1)), int(m.group(2)), today)
    if _TOMORROW.search(text):
        return DayRef(today + timedelta(days=1), "tomorrow")
    if _TODAY.search(text):
        return DayRef(today, "today")
    if allow_weekday_names:
        for wd, rx in _WEEKDAY_RE.items():
            if rx.search(text):
                ahead = (wd - today.weekday()) % 7 or 7
                return DayRef(today + timedelta(days=ahead), "weekday")
    return None


def _explicit(day: int, month: int, today: date) -> DayRef | None:
    for year in (today.year, today.year + 1):
        try:
            d = date(year, month, day)
        except ValueError:
            return None
        if d >= today - timedelta(days=1) or year == today.year + 1:
            return DayRef(d, "explicit")
    return None


# --------------------------------------------------------------------------- address

_PIN6 = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_PIN5 = re.compile(r"(?<!\d)(\d{5})(?!\d)")
_PIN_KEY = re.compile(
    rf"(?:{_L}pin\s*code|{_L}pincode|{_L}pin{_R}|पिन\s*कोड|पिनकोड|पिन|பின்\s*கோடு|பின்கோடு|பின்)\s*"
    rf"(?:is|hai|है|number|no\.?|:)?\s*(?=\d)",
    re.I,
)
_LANDMARK_PRE = re.compile(
    r"^(?:landmark|land\s*mark|near(?:by)?|opposite|opp\.?|beside|behind|next\s+to|close\s+to)\s*(?:is|:)?\s+(.+)$",
    re.I,
)
_LANDMARK_POST = re.compile(
    r"^(.+?)\s+(?:ke\s+paas|ke\s+pass|ke\s+saamne|ke\s+samne|के\s+पास|के\s+सामने|के\s+बगल\s+में|"
    r"அருகில்|அருகே|பக்கத்தில்|எதிரில்)$",
    re.I,
)
_ADDR_PREFIX = re.compile(
    r"^(?:it\s+is|it's|its|my\s+address\s+is|the\s+address\s+is|address\s+is|full\s+address\s*:?|new\s+address\s*:?|"
    r"address\s*:|correct\s+address\s*:?|ye\s+hai|यह\s+है|ये\s+है)\s*[:,-]?\s*",
    re.I,
)
_ADDR_HINT = _alt([
    "house", "flat", "plot", "landmark", "near", "nearby", "opposite", "address", "pin", "pincode", "pin code",
    "ke paas", "ghar ka number", "house no", "door no", "street", "road", "sector", "colony", "nagar", "apartment",
    "पता", "पिनकोड", "पिन", "के पास", "मकान", "घर",
    "முகவரி", "பின்கோடு", "அருகில்", "வீடு",
])


@dataclass
class AddressParts:
    line1: str | None = None
    landmark: str | None = None
    pincode: str | None = None  # valid-looking 6 digits
    bad_pincode: str | None = None  # 5 digits (or other wrong length): rejected locally, never written

    def any(self) -> bool:
        return bool(self.line1 or self.landmark or self.pincode or self.bad_pincode)


def _clean(seg: str) -> str:
    return seg.strip().strip(".,;:|-–—।\"' ").strip()


def parse_address(text: str) -> AddressParts:
    t = normalize_digits(text).strip()
    parts = AddressParts()
    m = _PIN6.search(t)
    if m:
        parts.pincode = m.group(1)
    else:
        m5 = _PIN5.search(t)
        if m5:
            parts.bad_pincode = m5.group(1)
    # Remove the pin (with its keyword) from the text so it never leaks into line1/landmark.
    pin_str = parts.pincode or parts.bad_pincode
    body = t
    if pin_str:
        body = re.sub(_PIN_KEY.pattern + re.escape(pin_str), " ", body, flags=re.I)
        body = body.replace(pin_str, " ")

    # Keep only the sentences that are about the address: a number (house/plot) or a landmark phrase.
    # This drops chatter before ("The address is wrong.") and after ("Please deliver tomorrow evening").
    sentences = [x.strip() for x in re.split(r"(?<=[.।:!?])\s+", body.strip()) if x.strip()]
    kept = [x for x in sentences if _house_digit(x) or _is_landmark_sentence(x)]
    body = " ".join(kept)
    body = _ADDR_PREFIX.sub("", body.strip())

    segments = [_clean(x) for x in re.split(r"[,\n;]", body)]
    segments = [x for x in segments if x]
    keep: list[str] = []
    for seg in segments:
        mm = _LANDMARK_PRE.match(seg) or _LANDMARK_POST.match(seg)
        if mm and not parts.landmark:
            parts.landmark = _clean(mm.group(1))
            continue
        keep.append(seg)
    # line1 needs a house/plot number *and* some address context. "5 pm tomorrow" has a digit but is no address.
    has_context = bool(pin_str or parts.landmark or _ADDR_WORD.search(t))
    if has_context and any(_house_digit(x) for x in keep):
        line1 = ", ".join(x for x in keep if _clean(x))
        parts.line1 = _clean(_ADDR_PREFIX.sub("", line1)) or None
    return parts


_TIME_OR_DATE = re.compile(
    r"\b\d{1,2}(?::\d\d)?\s*(?:am|pm)\b|\b\d{1,2}(?:st|nd|rd|th)?\s*(?:of\s+)?(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b|"
    r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s*\d{1,2}\b|\b\d{1,2}/\d{1,2}\b|"
    r"\bin\s+\d\s+days?\b|\b\d\s+(?:din|दिन)\b",
    re.I,
)
_ADDR_WORD = _alt([
    "house", "flat", "plot", "sector", "road", "street", "lane", "nagar", "colony", "apartment", "apartments",
    "building", "block", "cross", "floor", "layout", "society", "tower", "villa", "ghar", "address", "pincode", "pin",
    "मकान", "घर", "पता", "பின்கோடு", "வீடு", "முகவரி",
])


def _house_digit(text: str) -> bool:
    """A digit that is part of an address, not of a time ("5 pm") or a date ("24 Dec")."""
    return bool(re.search(r"\d", _TIME_OR_DATE.sub(" ", text)))


def _is_landmark_sentence(sentence: str) -> bool:
    s = _clean(sentence)
    return bool(_LANDMARK_PRE.match(s) or _LANDMARK_POST.match(s))


@dataclass
class NLU:
    text: str
    lang: str
    norm: str = ""
    opt_out: bool = False
    abuse: bool = False
    human: bool = False
    money: bool = False
    offtopic: bool = False
    prepaid: bool = False
    rto: bool = False
    yes: bool = False
    no: bool = False
    strong_confirm: bool = False
    thanks: bool = False
    day: DayRef | None = None
    slot: str | None = None
    address: AddressParts = field(default_factory=AddressParts)
    question: bool = False

    @property
    def has_address(self) -> bool:
        return self.address.any()

    @property
    def has_reattempt(self) -> bool:
        return self.day is not None or self.slot is not None

    @property
    def has_domain_info(self) -> bool:
        return self.has_address or self.prepaid or self.rto or self.has_reattempt


def is_opt_out(raw: str) -> bool:
    t = _norm(raw)
    if _STOP_EXACT.match(t):
        return True
    return any(p.search(t) for p in _OPT_OUT)


def parse(text: str, today: date, current_lang: str = "en") -> NLU:
    norm = _norm(text)
    lang = detect_language(text, current_lang)
    n = NLU(text=text, lang=lang, norm=norm)
    n.opt_out = is_opt_out(text)
    n.abuse = bool(_ABUSE.search(norm))
    n.human = bool(_HUMAN.search(norm))
    n.money = bool(_MONEY.search(norm) or _PERCENT_OFF.search(norm))
    n.question = "?" in text or "？" in text
    n.thanks = bool(_THANKS.search(norm))

    n.address = parse_address(text)
    pin_in_text = bool(n.address.pincode or n.address.bad_pincode)
    # An address message ("... Monday Market ... pincode 400001") must not be read as a weekday request.
    n.day = parse_day(norm, today, allow_weekday_names=not pin_in_text)
    n.slot = parse_slot(norm) if not (pin_in_text and n.day is None) else None
    if n.address.line1 and n.day and n.day.how == "explicit" and pin_in_text:
        n.day = None  # "Sector 21/12" style false positives inside an address

    # "I am free tomorrow evening" is about time, not money. No reply promises anything free either way.
    n.money = n.money or (bool(_FREE.search(norm)) and not n.has_reattempt)
    cod_phrase = bool(_COD_PHRASE.search(norm))
    n.prepaid = bool(_PREPAID.search(norm)) and not cod_phrase
    n.rto = bool(_RTO.search(norm))
    n.offtopic = bool(_OFFTOPIC.search(norm)) and n.slot is None
    n.strong_confirm = bool(_STRONG_CONFIRM.search(norm))
    n.no = bool(_NO.search(norm))
    n.yes = bool(_YES.search(norm) or _YES_WHOLE.match(norm))
    # An address message ("pata galat hai") is a statement about the address, not a "no" answer.
    if n.has_address and n.no and not _short_reply(norm):
        n.no = False
    return n


def _short_reply(norm: str) -> bool:
    return len(norm.split()) <= 4


def address_signal(text: str) -> bool:
    """Cheap check used by the LLM-fallback gate: does this text look like it carries an address?"""
    return parse_address(text).any() or bool(_ADDR_HINT.search(_norm(text)))

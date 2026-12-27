"""Customer-facing reply templates: English, Hinglish, Hindi (Devanagari), Tamil (Tamil script).

Every word the customer reads comes from here (an LLM never writes customer text). Replies are
short, one question at a time, and always show the *absolute* date and weekday so a booking can
never be misread ("Thu, 24 Dec · evening (4–8 pm)").

Rules these templates follow (enforced by tests/test_templates.py):
* every key has all four languages and the same placeholders in each
* nothing promises a discount, refund, cashback or anything free
* a Hinglish template reads as Hinglish, a Hindi one as Devanagari, a Tamil one as Tamil script

The Hindi and Tamil strings are plain and short on purpose. Have a native speaker read them once
before launch (listed in docs/discovery.md as an open item).
"""

from __future__ import annotations

import re
from datetime import date

from app.agent.lang import LANGS

_WEEKDAY = {
    "en": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
    "hi": ["सोमवार", "मंगलवार", "बुधवार", "गुरुवार", "शुक्रवार", "शनिवार", "रविवार"],
    "ta": ["திங்கள்", "செவ்வாய்", "புதன்", "வியாழன்", "வெள்ளி", "சனி", "ஞாயிறு"],
}
_MONTH = {
    "en": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
    "hi": ["जनवरी", "फ़रवरी", "मार्च", "अप्रैल", "मई", "जून", "जुलाई", "अगस्त", "सितंबर", "अक्टूबर", "नवंबर", "दिसंबर"],
    "ta": ["ஜனவரி", "பிப்ரவரி", "மார்ச்", "ஏப்ரல்", "மே", "ஜூன்", "ஜூலை", "ஆகஸ்ட்", "செப்டம்பர்", "அக்டோபர்",
           "நவம்பர்", "டிசம்பர்"],
}
_SLOT = {
    "en": {"morning": "morning (9 am–12 pm)", "afternoon": "afternoon (12–4 pm)", "evening": "evening (4–8 pm)"},
    "hinglish": {"morning": "subah (9 am–12 pm)", "afternoon": "dopahar (12–4 pm)", "evening": "shaam (4–8 pm)"},
    "hi": {"morning": "सुबह (9 से 12 बजे)", "afternoon": "दोपहर (12 से 4 बजे)", "evening": "शाम (4 से 8 बजे)"},
    "ta": {"morning": "காலை (9–12 மணி)", "afternoon": "மதியம் (12–4 மணி)", "evening": "மாலை (4–8 மணி)"},
}
_FIELDS = {
    "en": {"line1": "house/flat number and street", "landmark": "a landmark", "pincode": "6-digit pincode", "and": "and"},
    "hinglish": {"line1": "ghar/flat number aur gali", "landmark": "ek landmark", "pincode": "6 digit ka pincode",
                 "and": "aur"},
    "hi": {"line1": "मकान/फ़्लैट नंबर और गली", "landmark": "एक लैंडमार्क", "pincode": "6 अंकों का पिनकोड", "and": "और"},
    "ta": {"line1": "வீடு/ஃபிளாட் எண் மற்றும் தெரு", "landmark": "ஒரு அடையாளம்", "pincode": "6 இலக்க பின்கோடு",
           "and": "மற்றும்"},
}


def fmt_date(d: date, lang: str) -> str:
    """'Thu, 24 Dec' / 'गुरुवार, 24 दिसंबर' / 'வியாழன், 24 டிசம்பர்'."""
    k = "en" if lang in ("en", "hinglish") else lang
    return f"{_WEEKDAY[k][d.weekday()]}, {d.day} {_MONTH[k][d.month - 1]}"


def fmt_slot(slot: str, lang: str) -> str:
    return _SLOT[lang][slot]


def fmt_fields(missing: list[str], lang: str) -> str:
    names = [_FIELDS[lang][m] for m in missing]
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + f" {_FIELDS[lang]['and']} " + names[-1]


_OPTIONS = {
    "en": {"reattempt": "a new delivery day and time", "address_update": "an address change", "prepaid": "online payment",
           "rto": "returning the order", "or": "or"},
    "hinglish": {"reattempt": "nayi delivery ka din aur samay", "address_update": "address badalna",
                 "prepaid": "online payment", "rto": "order wapas bhejna", "or": "ya"},
    "hi": {"reattempt": "नई डिलीवरी का दिन और समय", "address_update": "पता बदलना", "prepaid": "ऑनलाइन भुगतान",
           "rto": "ऑर्डर वापस भेजना", "or": "या"},
    "ta": {"reattempt": "புதிய டெலிவரி நாள் மற்றும் நேரம்", "address_update": "முகவரி மாற்றம்",
           "prepaid": "ஆன்லைன் கட்டணம்", "rto": "ஆர்டரைத் திருப்பி அனுப்புதல்", "or": "அல்லது"},
}


def fmt_options(allowed: frozenset[str], lang: str) -> str:
    """What the customer can ask for. An action the brand does not allow is never offered."""
    words = _OPTIONS[lang]
    names = [text for action, text in words.items() if action in allowed]
    return ", ".join(names[:-1]) + f" {words['or']} " + names[-1]


# Each entry: {lang: text}. Placeholders: {name} {brand} {item} {amount} {first} {last} {date} {slot}
# {line1} {landmark} {pincode} {city} {fields} {link} {support} {warn} {options} {key}
T: dict[str, dict[str, str]] = {
    # ------------------------------------------------------------------ openers
    "opener_not_reachable": {
        "en": "Hi {name}, this is Dellivery about your {brand} order ({item}, ₹{amount} cash on delivery). "
              "We tried to deliver but couldn't reach you. When should we come again? Please reply with a day "
              "({first} to {last}, no Sundays) and a time: morning, afternoon or evening.",
        "hinglish": "Namaste {name}, Dellivery se message hai aapke {brand} order ({item}, ₹{amount} COD) ke baare mein. "
                    "Hum delivery ke liye aaye the par aapse baat nahi ho paayi. Hum dobara kab aayein? Kripya din "
                    "({first} se {last}, Sunday chhodkar) aur samay bataiye: subah, dopahar ya shaam.",
        "hi": "नमस्ते {name}, यह Dellivery की ओर से संदेश है। आपके {brand} ऑर्डर ({item}, ₹{amount} कैश ऑन डिलीवरी) की "
              "डिलीवरी के लिए हम आए थे, पर आपसे संपर्क नहीं हो पाया। हम दोबारा कब आएँ? कृपया दिन ({first} से {last}, "
              "रविवार छोड़कर) और समय बताइए: सुबह, दोपहर या शाम।",
        "ta": "வணக்கம் {name}, இது Dellivery. உங்கள் {brand} ஆர்டருக்கு ({item}, ₹{amount} கேஷ் ஆன் டெலிவரி) டெலிவரி "
              "செய்ய வந்தோம், ஆனால் உங்களைத் தொடர்பு கொள்ள முடியவில்லை. மீண்டும் எப்போது வரலாம்? நாள் ({first} முதல் "
              "{last} வரை, ஞாயிறு தவிர) மற்றும் நேரம் (காலை, மதியம் அல்லது மாலை) தெரிவிக்கவும்.",
    },
    "opener_future": {
        "en": "Hi {name}, this is Dellivery. You asked us to deliver your {brand} order ({item}) later. Which day "
              "({first} to {last}, no Sundays) and time suits you: morning, afternoon or evening?",
        "hinglish": "Namaste {name}, Dellivery se message hai. Aapne apna {brand} order ({item}) baad mein mangaya tha. "
                    "Kaunsa din ({first} se {last}, Sunday chhodkar) aur kaunsa samay theek rahega: subah, dopahar ya shaam?",
        "hi": "नमस्ते {name}, यह Dellivery की ओर से संदेश है। आपने अपना {brand} ऑर्डर ({item}) बाद में मँगवाने को कहा था। "
              "कौन सा दिन ({first} से {last}, रविवार छोड़कर) और कौन सा समय ठीक रहेगा: सुबह, दोपहर या शाम?",
        "ta": "வணக்கம் {name}, இது Dellivery. உங்கள் {brand} ஆர்டரை ({item}) பிறகு டெலிவரி செய்யச் சொன்னீர்கள். எந்த நாள் "
              "({first} முதல் {last} வரை, ஞாயிறு தவிர) மற்றும் எந்த நேரம் வசதி: காலை, மதியம் அல்லது மாலை?",
    },
    "opener_address_house": {
        "en": "Hi {name}, this is Dellivery. We couldn't deliver your {brand} order ({item}) because the house number "
              "is missing in the address. Please send your full address with house/flat number, a landmark and the "
              "6-digit pincode.",
        "hinglish": "Namaste {name}, Dellivery se message hai. Aapke {brand} order ({item}) ki delivery nahi ho payi kyunki "
                    "address mein ghar ka number nahi hai. Kripya poora address bhejiye: ghar/flat number, landmark "
                    "aur 6 digit ka pincode.",
        "hi": "नमस्ते {name}, यह Dellivery की ओर से संदेश है। आपके {brand} ऑर्डर ({item}) की डिलीवरी नहीं हो पाई क्योंकि पते में "
              "मकान नंबर नहीं है। कृपया पूरा पता भेजिए: मकान/फ़्लैट नंबर, लैंडमार्क और 6 अंकों का पिनकोड।",
        "ta": "வணக்கம் {name}, இது Dellivery. உங்கள் {brand} ஆர்டரை ({item}) டெலிவரி செய்ய முடியவில்லை, ஏனெனில் முகவரியில் "
              "வீட்டு எண் இல்லை. முழு முகவரியை அனுப்பவும்: வீடு/ஃபிளாட் எண், அடையாளம் மற்றும் 6 இலக்க பின்கோடு.",
    },
    "opener_address_landmark": {
        "en": "Hi {name}, this is Dellivery. Our courier couldn't find the address for your {brand} order ({item}). "
              "Please send your full address with house/flat number, a nearby landmark and the 6-digit pincode.",
        "hinglish": "Namaste {name}, Dellivery se message hai. Hamare courier ko aapke {brand} order ({item}) ka address "
                    "nahi mila. Kripya poora address bhejiye: ghar/flat number, paas ka landmark aur 6 digit ka pincode.",
        "hi": "नमस्ते {name}, यह Dellivery की ओर से संदेश है। हमारे कूरियर को आपके {brand} ऑर्डर ({item}) का पता नहीं मिला। "
              "कृपया पूरा पता भेजिए: मकान/फ़्लैट नंबर, पास का लैंडमार्क और 6 अंकों का पिनकोड।",
        "ta": "வணக்கம் {name}, இது Dellivery. உங்கள் {brand} ஆர்டரின் ({item}) முகவரியை எங்கள் கூரியரால் கண்டுபிடிக்க "
              "முடியவில்லை. முழு முகவரியை அனுப்பவும்: வீடு/ஃபிளாட் எண், அருகில் உள்ள அடையாளம் மற்றும் 6 இலக்க பின்கோடு.",
    },
    "opener_address_pin": {
        "en": "Hi {name}, this is Dellivery. The pincode on your {brand} order ({item}) doesn't match the address. "
              "Please send the correct 6-digit pincode, and a landmark near your home.",
        "hinglish": "Namaste {name}, Dellivery se message hai. Aapke {brand} order ({item}) ka pincode address se match nahi "
                    "kar raha. Kripya sahi 6 digit ka pincode aur ghar ke paas ka ek landmark bhejiye.",
        "hi": "नमस्ते {name}, यह Dellivery की ओर से संदेश है। आपके {brand} ऑर्डर ({item}) का पिनकोड पते से मेल नहीं खा रहा। "
              "कृपया सही 6 अंकों का पिनकोड और घर के पास का एक लैंडमार्क भेजिए।",
        "ta": "வணக்கம் {name}, இது Dellivery. உங்கள் {brand} ஆர்டரின் ({item}) பின்கோடு முகவரியுடன் பொருந்தவில்லை. சரியான "
              "6 இலக்க பின்கோடு மற்றும் வீட்டின் அருகில் உள்ள அடையாளத்தை அனுப்பவும்.",
    },
    "opener_cod": {
        "en": "Hi {name}, this is Dellivery. Cash wasn't ready for your {brand} order ({item}, ₹{amount}). You can pay "
              "online with a secure link, or pick a new delivery day ({first} to {last}, no Sundays) and time. "
              "What would you like?",
        "hinglish": "Namaste {name}, Dellivery se message hai. Aapke {brand} order ({item}, ₹{amount}) ke time cash ready nahi "
                    "tha. Aap secure link se online pay kar sakte hain, ya nayi delivery ka din ({first} se {last}, "
                    "Sunday chhodkar) aur samay bata sakte hain. Aap kya chahenge?",
        "hi": "नमस्ते {name}, यह Dellivery की ओर से संदेश है। आपके {brand} ऑर्डर ({item}, ₹{amount}) के समय नकद तैयार नहीं था। "
              "आप सुरक्षित लिंक से ऑनलाइन भुगतान कर सकते हैं, या नई डिलीवरी का दिन ({first} से {last}, रविवार छोड़कर) और "
              "समय बता सकते हैं। आप क्या चाहेंगे?",
        "ta": "வணக்கம் {name}, இது Dellivery. உங்கள் {brand} ஆர்டருக்கு ({item}, ₹{amount}) பணம் தயாராக இல்லை. பாதுகாப்பான "
              "லிங்க் மூலம் ஆன்லைனில் செலுத்தலாம், அல்லது புதிய டெலிவரி நாள் ({first} முதல் {last} வரை, ஞாயிறு தவிர) மற்றும் "
              "நேரத்தைத் தெரிவிக்கலாம். எது வேண்டும்?",
    },
    "opener_refused_door": {
        "en": "Hi {name}, this is Dellivery. Delivery of your {brand} order ({item}, ₹{amount}) was declined at the door. "
              "Do you still want it? Pick a day ({first} to {last}, no Sundays) and time, or tell us to return it to "
              "the seller.",
        "hinglish": "Namaste {name}, Dellivery se message hai. Aapke {brand} order ({item}, ₹{amount}) ki delivery darwaze par "
                    "mana kar di gayi thi. Kya aapko ab bhi yeh chahiye? Din ({first} se {last}, Sunday chhodkar) aur samay "
                    "bataiye, ya order seller ko wapas bhejne ko kahiye.",
        "hi": "नमस्ते {name}, यह Dellivery की ओर से संदेश है। आपके {brand} ऑर्डर ({item}, ₹{amount}) की डिलीवरी दरवाज़े पर "
              "मना कर दी गई थी। क्या आपको अब भी यह चाहिए? दिन ({first} से {last}, रविवार छोड़कर) और समय बताइए, या ऑर्डर "
              "विक्रेता को वापस भेजने को कहिए।",
        "ta": "வணக்கம் {name}, இது Dellivery. உங்கள் {brand} ஆர்டரின் ({item}, ₹{amount}) டெலிவரி வாசலில் மறுக்கப்பட்டது. "
              "இது இன்னும் வேண்டுமா? நாள் ({first} முதல் {last} வரை, ஞாயிறு தவிர) மற்றும் நேரம் தெரிவிக்கவும், அல்லது "
              "ஆர்டரை விற்பனையாளருக்குத் திருப்பி அனுப்பச் சொல்லவும்.",
    },
    "opener_refused_not_ordered": {
        "en": "Hi {name}, this is Dellivery. Our courier noted that you didn't place this {brand} order ({item}, ₹{amount}). "
              "Could someone at home have ordered it? We can try delivery again, or return it to the seller. "
              "What would you like?",
        "hinglish": "Namaste {name}, Dellivery se message hai. Hamare courier ne likha hai ki aapne yeh {brand} order ({item}, "
                    "₹{amount}) nahi kiya. Kya ghar mein kisi ne order kiya ho sakta hai? Hum dobara delivery try kar "
                    "sakte hain, ya seller ko wapas bhej sakte hain. Aap kya chahenge?",
        "hi": "नमस्ते {name}, यह Dellivery की ओर से संदेश है। हमारे कूरियर ने लिखा है कि आपने यह {brand} ऑर्डर ({item}, "
              "₹{amount}) नहीं किया। क्या घर में किसी ने ऑर्डर किया हो सकता है? हम दोबारा डिलीवरी की कोशिश कर सकते हैं, या "
              "विक्रेता को वापस भेज सकते हैं। आप क्या चाहेंगे?",
        "ta": "வணக்கம் {name}, இது Dellivery. இந்த {brand} ஆர்டரை ({item}, ₹{amount}) நீங்கள் செய்யவில்லை என்று எங்கள் "
              "கூரியர் குறித்துள்ளார். வீட்டில் வேறு யாராவது ஆர்டர் செய்திருக்கலாமா? மீண்டும் டெலிவரி செய்ய முயற்சிக்கலாம், "
              "அல்லது விற்பனையாளருக்குத் திருப்பி அனுப்பலாம். எது வேண்டும்?",
    },
    # For brands that do not let the bot take online payments or confirm returns (see brands.yaml).
    "opener_cod_slot": {
        "en": "Hi {name}, this is Dellivery. Cash wasn't ready for your {brand} order ({item}, ₹{amount}). When should we "
              "come again? Please reply with a day ({first} to {last}, no Sundays) and a time: morning, afternoon or evening.",
        "hinglish": "Namaste {name}, Dellivery se message hai. Aapke {brand} order ({item}, ₹{amount}) ke time cash ready nahi "
                    "tha. Hum dobara kab aayein? Kripya din ({first} se {last}, Sunday chhodkar) aur samay bataiye: subah, "
                    "dopahar ya shaam.",
        "hi": "नमस्ते {name}, यह Dellivery की ओर से संदेश है। आपके {brand} ऑर्डर ({item}, ₹{amount}) के समय नकद तैयार नहीं था। "
              "हम दोबारा कब आएँ? कृपया दिन ({first} से {last}, रविवार छोड़कर) और समय बताइए: सुबह, दोपहर या शाम।",
        "ta": "வணக்கம் {name}, இது Dellivery. உங்கள் {brand} ஆர்டருக்கு ({item}, ₹{amount}) பணம் தயாராக இல்லை. மீண்டும் "
              "எப்போது வரலாம்? நாள் ({first} முதல் {last} வரை, ஞாயிறு தவிர) மற்றும் நேரம் (காலை, மதியம் அல்லது மாலை) "
              "தெரிவிக்கவும்.",
    },
    "opener_refused_slot": {
        "en": "Hi {name}, this is Dellivery. Your {brand} order ({item}, ₹{amount}) was not accepted at the door. Do you still "
              "want it? Pick a day ({first} to {last}, no Sundays) and time. If not, tell us and our support team will "
              "contact you.",
        "hinglish": "Namaste {name}, Dellivery se message hai. Aapka {brand} order ({item}, ₹{amount}) darwaze par nahi liya "
                    "gaya tha. Kya aapko ab bhi yeh chahiye? Din ({first} se {last}, Sunday chhodkar) aur samay bataiye. Agar "
                    "nahi chahiye toh bataiye, hamari support team aapse sampark karegi.",
        "hi": "नमस्ते {name}, यह Dellivery की ओर से संदेश है। आपका {brand} ऑर्डर ({item}, ₹{amount}) दरवाज़े पर नहीं लिया गया था। "
              "क्या आपको अब भी यह चाहिए? दिन ({first} से {last}, रविवार छोड़कर) और समय बताइए। अगर नहीं चाहिए तो बताइए, हमारी "
              "सपोर्ट टीम आपसे संपर्क करेगी।",
        "ta": "வணக்கம் {name}, இது Dellivery. உங்கள் {brand} ஆர்டர் ({item}, ₹{amount}) வாசலில் பெறப்படவில்லை. இது இன்னும் "
              "வேண்டுமா? நாள் ({first} முதல் {last} வரை, ஞாயிறு தவிர) மற்றும் நேரம் தெரிவிக்கவும். வேண்டாம் என்றால் "
              "சொல்லுங்கள், எங்கள் ஆதரவு குழு உங்களைத் தொடர்பு கொள்ளும்.",
    },
    # ------------------------------------------------------------------ reattempt
    "ask_slot": {
        "en": "Got it, {date}. Which time suits you: morning (9 am–12 pm), afternoon (12–4 pm) or evening (4–8 pm)?",
        "hinglish": "Theek hai, {date}. Kaunsa samay theek rahega: subah (9 am–12 pm), dopahar (12–4 pm) ya shaam (4–8 pm)?",
        "hi": "ठीक है, {date}। कौन सा समय ठीक रहेगा: सुबह (9 से 12 बजे), दोपहर (12 से 4 बजे) या शाम (4 से 8 बजे)?",
        "ta": "சரி, {date}. எந்த நேரம் வசதி: காலை (9–12 மணி), மதியம் (12–4 மணி) அல்லது மாலை (4–8 மணி)?",
    },
    "ask_day": {
        "en": "Got it, {slot}. Which day? We can come from {first} to {last} (no Sundays).",
        "hinglish": "Theek hai, {slot}. Kaunsa din? Hum {first} se {last} tak aa sakte hain (Sunday chhodkar).",
        "hi": "ठीक है, {slot}। कौन सा दिन? हम {first} से {last} तक आ सकते हैं (रविवार छोड़कर)।",
        "ta": "சரி, {slot}. எந்த நாள்? {first} முதல் {last} வரை வரலாம் (ஞாயிறு தவிர).",
    },
    "ask_day_and_slot": {
        "en": "Please tell me the day ({first} to {last}, no Sundays) and time (morning, afternoon or evening) for the next "
              "delivery attempt.",
        "hinglish": "Kripya agli delivery ke liye din ({first} se {last}, Sunday chhodkar) aur samay (subah, dopahar ya shaam) "
                    "bataiye.",
        "hi": "कृपया अगली डिलीवरी के लिए दिन ({first} से {last}, रविवार छोड़कर) और समय (सुबह, दोपहर या शाम) बताइए।",
        "ta": "அடுத்த டெலிவரிக்கு நாள் ({first} முதல் {last} வரை, ஞாயிறு தவிர) மற்றும் நேரம் (காலை, மதியம் அல்லது மாலை) "
              "தெரிவிக்கவும்.",
    },
    "confirm_reattempt": {
        "en": "{date} · {slot}: shall I book this delivery attempt? Reply Yes or No.",
        "hinglish": "{date} · {slot}: kya main yeh delivery book kar doon? Haan ya Nahi bataiye.",
        "hi": "{date} · {slot}: क्या मैं यह डिलीवरी बुक कर दूँ? हाँ या नहीं बताइए।",
        "ta": "{date} · {slot}: இந்த டெலிவரியை பதிவு செய்யலாமா? ஆம் அல்லது இல்லை என்று பதிலளிக்கவும்.",
    },
    "confirm_reattempt_sunday": {
        "en": "We don't deliver on Sundays, so the closest option is {date} · {slot}. Shall I book it? Reply Yes or No.",
        "hinglish": "Sunday ko delivery nahi hoti, isliye sabse paas ka option hai {date} · {slot}. Kya main book kar doon? "
                    "Haan ya Nahi bataiye.",
        "hi": "रविवार को डिलीवरी नहीं होती, इसलिए सबसे नज़दीकी विकल्प है {date} · {slot}। क्या मैं बुक कर दूँ? हाँ या नहीं बताइए।",
        "ta": "ஞாயிற்றுக்கிழமை டெலிவரி இல்லை, அதனால் அருகிலுள்ள வாய்ப்பு {date} · {slot}. பதிவு செய்யலாமா? ஆம் அல்லது இல்லை "
              "என்று பதிலளிக்கவும்.",
    },
    "confirm_reattempt_limit": {
        "en": "We can only schedule up to {last}. The latest option is {date} · {slot}. Shall I book it? Reply Yes or No.",
        "hinglish": "Hum sirf {last} tak schedule kar sakte hain. Sabse door ka option hai {date} · {slot}. Kya main book "
                    "kar doon? Haan ya Nahi bataiye.",
        "hi": "हम केवल {last} तक शेड्यूल कर सकते हैं। सबसे देर का विकल्प है {date} · {slot}। क्या मैं बुक कर दूँ? हाँ या नहीं बताइए।",
        "ta": "{last} வரை மட்டுமே திட்டமிட முடியும். கடைசி வாய்ப்பு {date} · {slot}. பதிவு செய்யலாமா? ஆம் அல்லது இல்லை "
              "என்று பதிலளிக்கவும்.",
    },
    "confirm_reattempt_passed": {
        "en": "That time has already passed. The next option is {date} · {slot}. Shall I book it? Reply Yes or No.",
        "hinglish": "Woh samay nikal chuka hai. Agla option hai {date} · {slot}. Kya main book kar doon? Haan ya Nahi bataiye.",
        "hi": "वह समय निकल चुका है। अगला विकल्प है {date} · {slot}। क्या मैं बुक कर दूँ? हाँ या नहीं बताइए।",
        "ta": "அந்த நேரம் முடிந்துவிட்டது. அடுத்த வாய்ப்பு {date} · {slot}. பதிவு செய்யலாமா? ஆம் அல்லது இல்லை என்று பதிலளிக்கவும்.",
    },
    "reattempt_ok": {
        "en": "Done! Your delivery is booked for {date}, {slot}. Please keep your phone nearby.",
        "hinglish": "Ho gaya! Aapki delivery {date}, {slot} ke liye book ho gayi hai. Kripya apna phone paas rakhiye.",
        "hi": "हो गया! आपकी डिलीवरी {date}, {slot} के लिए बुक हो गई है। कृपया अपना फ़ोन पास रखिए।",
        "ta": "முடிந்தது! உங்கள் டெலிவரி {date}, {slot} அன்று பதிவு செய்யப்பட்டது. தயவுசெய்து உங்கள் போனை அருகில் வைத்திருங்கள்.",
    },
    "bad_date": {
        "en": "That date isn't available. Please choose a day between {first} and {last} (no Sundays).",
        "hinglish": "Woh date available nahi hai. Kripya {first} aur {last} ke beech ka koi din chuniye (Sunday chhodkar).",
        "hi": "वह तारीख़ उपलब्ध नहीं है। कृपया {first} और {last} के बीच का कोई दिन चुनिए (रविवार छोड़कर)।",
        "ta": "அந்த தேதி கிடைக்கவில்லை. {first} முதல் {last} வரை ஒரு நாளைத் தேர்ந்தெடுக்கவும் (ஞாயிறு தவிர).",
    },
    # ------------------------------------------------------------------ address
    "ask_address_missing": {
        "en": "Thanks. To fix the address I still need: {fields}. Please send it.",
        "hinglish": "Shukriya. Address theek karne ke liye mujhe abhi chahiye: {fields}. Kripya bhejiye.",
        "hi": "धन्यवाद। पता ठीक करने के लिए मुझे अभी चाहिए: {fields}। कृपया भेजिए।",
        "ta": "நன்றி. முகவரியைச் சரிசெய்ய இன்னும் தேவை: {fields}. தயவுசெய்து அனுப்பவும்.",
    },
    "pin_invalid": {
        "en": "That pincode doesn't look right: Indian pincodes have 6 digits. Please send the correct 6-digit pincode.",
        "hinglish": "Yeh pincode sahi nahi lag raha: pincode 6 digit ka hota hai. Kripya sahi 6 digit ka pincode bhejiye.",
        "hi": "यह पिनकोड सही नहीं लग रहा: पिनकोड 6 अंकों का होता है। कृपया सही 6 अंकों का पिनकोड भेजिए।",
        "ta": "இந்த பின்கோடு சரியாகத் தெரியவில்லை: பின்கோடு 6 இலக்கம் கொண்டது. சரியான 6 இலக்க பின்கோடை அனுப்பவும்.",
    },
    "pin_unserviceable": {
        "en": "Sorry, we can't deliver to pincode {pincode}. Please check it and send another 6-digit pincode.",
        "hinglish": "Maaf kijiye, pincode {pincode} par hum delivery nahi kar sakte. Kripya check karke doosra 6 digit ka "
                    "pincode bhejiye.",
        "hi": "माफ़ कीजिए, पिनकोड {pincode} पर हम डिलीवरी नहीं कर सकते। कृपया जाँचकर दूसरा 6 अंकों का पिनकोड भेजिए।",
        "ta": "மன்னிக்கவும், பின்கோடு {pincode} க்கு எங்களால் டெலிவரி செய்ய முடியாது. சரிபார்த்து வேறு 6 இலக்க பின்கோடை "
              "அனுப்பவும்.",
    },
    "confirm_address": {
        "en": "Please confirm your new address: {line1}, near {landmark}, {pincode}.{warn} Shall I update it? Reply Yes or No.",
        "hinglish": "Kripya apna naya address confirm kijiye: {line1}, {landmark} ke paas, {pincode}.{warn} Kya main update "
                    "kar doon? Haan ya Nahi bataiye.",
        "hi": "कृपया अपना नया पता पक्का कीजिए: {line1}, {landmark} के पास, {pincode}।{warn} क्या मैं अपडेट कर दूँ? हाँ या नहीं बताइए।",
        "ta": "உங்கள் புதிய முகவரியை உறுதிப்படுத்தவும்: {line1}, {landmark} அருகில், {pincode}.{warn} புதுப்பிக்கலாமா? ஆம் "
              "அல்லது இல்லை என்று பதிலளிக்கவும்.",
    },
    "warn_pin_city": {
        "en": " (Note: pincode {pincode} usually isn't in {city}. Please double-check.)",
        "hinglish": " (Dhyan dein: pincode {pincode} aam taur par {city} ka nahi hota. Ek baar check kar lijiye.)",
        "hi": " (ध्यान दें: पिनकोड {pincode} आम तौर पर {city} का नहीं होता। कृपया एक बार जाँच लीजिए।)",
        "ta": " (கவனிக்கவும்: பின்கோடு {pincode} பொதுவாக {city} க்கு உரியது அல்ல. தயவுசெய்து சரிபார்க்கவும்.)",
    },
    "address_ok": {
        "en": "Done, your address is updated. If you'd like, reply with a day and time (morning, afternoon or evening) and I'll "
              "schedule the delivery too.",
        "hinglish": "Ho gaya, aapka address update ho gaya hai. Chahein toh din aur samay (subah, dopahar ya shaam) bhej "
                    "dijiye, main delivery bhi schedule kar dunga.",
        "hi": "हो गया, आपका पता अपडेट हो गया है। चाहें तो दिन और समय (सुबह, दोपहर या शाम) भेज दीजिए, मैं डिलीवरी भी शेड्यूल कर दूँगा।",
        "ta": "முடிந்தது, உங்கள் முகவரி புதுப்பிக்கப்பட்டது. விரும்பினால் நாள் மற்றும் நேரத்தை (காலை, மதியம் அல்லது மாலை) "
              "அனுப்புங்கள், டெலிவரியையும் திட்டமிடுகிறேன்.",
    },
    "address_updated": {
        "en": "Done, your address is updated.",
        "hinglish": "Ho gaya, aapka address update ho gaya hai.",
        "hi": "हो गया, आपका पता अपडेट हो गया है।",
        "ta": "முடிந்தது, உங்கள் முகவரி புதுப்பிக்கப்பட்டது.",
    },
    "confirm_address_and_slot": {
        "en": "Please confirm: new address {line1}, near {landmark}, {pincode}.{warn} And delivery on {date} · {slot}. "
              "Shall I do both? Reply Yes or No.",
        "hinglish": "Kripya confirm kijiye: naya address {line1}, {landmark} ke paas, {pincode}.{warn} Aur delivery {date} · "
                    "{slot} ko. Kya main dono kar doon? Haan ya Nahi bataiye.",
        "hi": "कृपया पक्का कीजिए: नया पता {line1}, {landmark} के पास, {pincode}।{warn} और डिलीवरी {date} · {slot} को। क्या मैं "
              "दोनों कर दूँ? हाँ या नहीं बताइए।",
        "ta": "உறுதிப்படுத்தவும்: புதிய முகவரி {line1}, {landmark} அருகில், {pincode}.{warn} மற்றும் டெலிவரி {date} · {slot}. "
              "இரண்டையும் செய்யலாமா? ஆம் அல்லது இல்லை என்று பதிலளிக்கவும்.",
    },
    "confirm_prepaid_and_slot": {
        "en": "I can switch this order to online payment (secure link for ₹{amount}) and book delivery for {date} · {slot}. "
              "Shall I do both? Reply Yes or No.",
        "hinglish": "Main is order ko online payment (₹{amount} ka secure link) par kar sakta hoon aur delivery {date} · {slot} "
                    "ko book kar sakta hoon. Kya main dono kar doon? Haan ya Nahi bataiye.",
        "hi": "मैं इस ऑर्डर को ऑनलाइन भुगतान (₹{amount} का सुरक्षित लिंक) पर कर सकता हूँ और डिलीवरी {date} · {slot} को बुक कर "
              "सकता हूँ। क्या मैं दोनों कर दूँ? हाँ या नहीं बताइए।",
        "ta": "இந்த ஆர்டரை ஆன்லைன் கட்டணத்துக்கு (₹{amount} க்கான பாதுகாப்பான லிங்க்) மாற்றி, டெலிவரியை {date} · {slot} க்கு "
              "பதிவு செய்யலாம். இரண்டையும் செய்யலாமா? ஆம் அல்லது இல்லை என்று பதிலளிக்கவும்.",
    },
    "prepaid_link": {
        "en": "Done! Pay securely here: {link} .",
        "hinglish": "Ho gaya! Yahan secure payment kijiye: {link} .",
        "hi": "हो गया! यहाँ सुरक्षित भुगतान कीजिए: {link} ।",
        "ta": "முடிந்தது! இங்கே பாதுகாப்பாகச் செலுத்துங்கள்: {link} .",
    },
    # ------------------------------------------------------------------ prepaid, RTO
    "confirm_prepaid": {
        "en": "I can switch this order to online payment and send a secure payment link for ₹{amount}. Shall I do that? "
              "Reply Yes or No.",
        "hinglish": "Main is order ko online payment par kar sakta hoon aur ₹{amount} ka secure payment link bhej sakta hoon. "
                    "Kya main kar doon? Haan ya Nahi bataiye.",
        "hi": "मैं इस ऑर्डर को ऑनलाइन भुगतान पर बदलकर ₹{amount} का सुरक्षित पेमेंट लिंक भेज सकता हूँ। क्या मैं कर दूँ? हाँ या नहीं बताइए।",
        "ta": "இந்த ஆர்டரை ஆன்லைன் கட்டணத்துக்கு மாற்றி ₹{amount} க்கான பாதுகாப்பான கட்டண லிங்கை அனுப்பலாம். செய்யலாமா? ஆம் "
              "அல்லது இல்லை என்று பதிலளிக்கவும்.",
    },
    "prepaid_ok": {
        "en": "Done! Pay securely here: {link} . Once paid, no cash is needed at delivery. Reply with a day and time "
              "(morning, afternoon or evening) if you'd like a delivery slot.",
        "hinglish": "Ho gaya! Yahan secure payment kijiye: {link} . Payment ke baad delivery par cash ki zaroorat nahi hai. "
                    "Delivery slot chahiye toh din aur samay (subah, dopahar ya shaam) bhej dijiye.",
        "hi": "हो गया! यहाँ सुरक्षित भुगतान कीजिए: {link} । भुगतान के बाद डिलीवरी पर नकद की ज़रूरत नहीं है। डिलीवरी स्लॉट चाहिए तो "
              "दिन और समय (सुबह, दोपहर या शाम) भेज दीजिए।",
        "ta": "முடிந்தது! இங்கே பாதுகாப்பாகச் செலுத்துங்கள்: {link} . பணம் செலுத்திய பிறகு டெலிவரியில் ரொக்கம் தேவையில்லை. "
              "டெலிவரி நேரம் வேண்டுமானால் நாள் மற்றும் நேரத்தை (காலை, மதியம் அல்லது மாலை) அனுப்புங்கள்.",
    },
    "confirm_rto": {
        "en": "Do you want us to cancel this delivery and return the order to the seller? Reply Yes to return it, or No to keep it.",
        "hinglish": "Kya aap chahte hain ki hum yeh delivery cancel karke order seller ko wapas bhej dein? Wapas bhejne ke liye "
                    "Haan, rakhne ke liye Nahi bataiye.",
        "hi": "क्या आप चाहते हैं कि हम यह डिलीवरी रद्द करके ऑर्डर विक्रेता को वापस भेज दें? वापस भेजने के लिए हाँ, रखने के लिए नहीं बताइए।",
        "ta": "இந்த டெலிவரியை ரத்து செய்து ஆர்டரை விற்பனையாளருக்குத் திருப்பி அனுப்பலாமா? திருப்ப ஆம், வைத்திருக்க இல்லை என்று "
              "பதிலளிக்கவும்.",
    },
    "rto_ok": {
        "en": "Understood. We've marked the order to be returned to the seller. Sorry for the trouble.",
        "hinglish": "Samajh gaye. Humne order ko seller ko wapas bhejne ke liye mark kar diya hai. Takleef ke liye maaf kijiye.",
        "hi": "समझ गए। हमने ऑर्डर को विक्रेता को वापस भेजने के लिए दर्ज कर दिया है। असुविधा के लिए खेद है।",
        "ta": "புரிந்தது. ஆர்டரை விற்பனையாளருக்குத் திருப்பி அனுப்ப பதிவு செய்துள்ளோம். சிரமத்துக்கு மன்னிக்கவும்.",
    },
    # ------------------------------------------------------------------ said on a call (see app.services.voice)
    "call_hello": {
        "en": "Hello {name}, this is Dellivery calling about your {brand} order, {item}. We could not deliver it.",
        "hinglish": "Namaste {name}, yeh Dellivery ka call hai, aapke {brand} order, {item}, ke baare mein. Hum delivery nahi "
                    "kar paaye.",
        "hi": "नमस्ते {name}, यह Dellivery का कॉल है, आपके {brand} ऑर्डर, {item}, के बारे में। हम डिलीवरी नहीं कर पाए।",
        "ta": "வணக்கம் {name}, உங்கள் {brand} ஆர்டர், {item}, குறித்து Dellivery அழைக்கிறது. எங்களால் டெலிவரி செய்ய முடியவில்லை.",
    },
    "call_slot": {
        "en": "For delivery on {date}, {slot}, press {key}.",
        "hinglish": "Agar {date}, {slot} theek hai toh {key} dabaiye.",
        "hi": "{date}, {slot} के लिए {key} दबाइए।",
        "ta": "{date}, {slot} டெலிவரிக்கு {key} ஐ அழுத்தவும்.",
    },
    "call_address": {
        "en": "We need your full address. Please send it in this chat.",
        "hinglish": "Humein aapka poora address chahiye. Kripya isi chat mein bhejiye.",
        "hi": "हमें आपका पूरा पता चाहिए। कृपया इसी चैट में भेजिए।",
        "ta": "உங்கள் முழு முகவரி தேவை. தயவுசெய்து இந்த சாட்டில் அனுப்பவும்.",
    },
    "call_return": {
        "en": "To return the order to the seller, press {key}.",
        "hinglish": "Order seller ko wapas bhejna hai toh {key} dabaiye.",
        "hi": "ऑर्डर विक्रेता को वापस भेजने के लिए {key} दबाइए।",
        "ta": "ஆர்டரை விற்பனையாளருக்குத் திருப்பி அனுப்ப {key} ஐ அழுத்தவும்.",
    },
    "call_person": {
        "en": "To talk to our team, press {key}.",
        "hinglish": "Hamari team se baat karni hai toh {key} dabaiye.",
        "hi": "हमारी टीम से बात करने के लिए {key} दबाइए।",
        "ta": "எங்கள் குழுவுடன் பேச {key} ஐ அழுத்தவும்.",
    },
    "call_yes_no": {
        "en": "For yes, press 1. For no, press 2.",
        "hinglish": "Haan ke liye 1 dabaiye, nahi ke liye 2.",
        "hi": "हाँ के लिए 1 दबाइए, नहीं के लिए 2।",
        "ta": "ஆம் என்றால் 1, இல்லை என்றால் 2 ஐ அழுத்தவும்.",
    },
    # ------------------------------------------------------------------ guardrails and housekeeping
    "declined": {
        "en": "No problem, nothing has been changed. Tell me what you'd like: {options}.",
        "hinglish": "Koi baat nahi, kuch badla nahi hai. Bataiye aap kya chahte hain: {options}.",
        "hi": "कोई बात नहीं, कुछ नहीं बदला है। बताइए आप क्या चाहते हैं: {options}।",
        "ta": "பரவாயில்லை, எதுவும் மாற்றப்படவில்லை. என்ன வேண்டும் என்று சொல்லுங்கள்: {options}.",
    },
    "opt_out_ok": {
        "en": "You're unsubscribed, we won't message you again. Sorry for the trouble.",
        "hinglish": "Aap unsubscribe ho gaye hain, hum aapko dobara message nahi karenge. Takleef ke liye maaf kijiye.",
        "hi": "आपको सदस्यता से हटा दिया गया है, हम आपको दोबारा संदेश नहीं भेजेंगे। असुविधा के लिए खेद है।",
        "ta": "நீங்கள் விலக்கப்பட்டுவிட்டீர்கள், இனி உங்களுக்கு செய்தி அனுப்ப மாட்டோம். சிரமத்துக்கு மன்னிக்கவும்.",
    },
    "abuse_close": {
        "en": "I'm sorry for the trouble, and I'll stop here. If you need help with this delivery, please contact {support}.",
        "hinglish": "Takleef ke liye maaf kijiye, main yahin ruk raha hoon. Is delivery mein madad chahiye toh {support} se "
                    "sampark kijiye.",
        "hi": "असुविधा के लिए खेद है, मैं यहीं रुकता हूँ। इस डिलीवरी में मदद चाहिए तो कृपया {support} से संपर्क कीजिए।",
        "ta": "சிரமத்துக்கு மன்னிக்கவும், இத்துடன் நிறுத்துகிறேன். இந்த டெலிவரிக்கு உதவி வேண்டுமானால் {support} ஐத் தொடர்பு "
              "கொள்ளவும்.",
    },
    "handoff": {
        "en": "I'm passing this to our support team. They will contact you soon.",
        "hinglish": "Main yeh hamari support team ko de raha hoon. Woh jaldi aapse sampark karenge.",
        "hi": "मैं यह हमारी सपोर्ट टीम को दे रहा हूँ। वे जल्द ही आपसे संपर्क करेंगे।",
        "ta": "இதை எங்கள் ஆதரவு குழுவிடம் ஒப்படைக்கிறேன். அவர்கள் விரைவில் உங்களைத் தொடர்பு கொள்வார்கள்.",
    },
    "handoff_change": {
        "en": "A change to your existing request needs our support team. I've passed it to them and they will contact you.",
        "hinglish": "Aapke maujooda request mein badlav ke liye hamari support team chahiye. Maine unhe bata diya hai, woh aapse "
                    "sampark karenge.",
        "hi": "आपके मौजूदा अनुरोध में बदलाव के लिए हमारी सपोर्ट टीम चाहिए। मैंने उन्हें बता दिया है, वे आपसे संपर्क करेंगे।",
        "ta": "உங்கள் தற்போதைய கோரிக்கையில் மாற்றம் செய்ய எங்கள் ஆதரவு குழு தேவை. அவர்களிடம் தெரிவித்துவிட்டேன், அவர்கள் "
              "உங்களைத் தொடர்பு கொள்வார்கள்.",
    },
    "no_promise": {
        "en": "Sorry, I'm not able to offer discounts, refunds or freebies. I can book another delivery attempt at the same price, "
              "or return the order to the seller. Which would you prefer?",
        "hinglish": "Maaf kijiye, main discount, refund ya free cheezein nahi de sakta. Main usi price par dobara delivery book "
                    "kar sakta hoon, ya order seller ko wapas bhej sakta hoon. Aap kya chahenge?",
        "hi": "माफ़ कीजिए, मैं छूट, रिफंड या मुफ़्त चीज़ें नहीं दे सकता। मैं उसी कीमत पर दोबारा डिलीवरी बुक कर सकता हूँ, या ऑर्डर "
              "विक्रेता को वापस भेज सकता हूँ। आप क्या चाहेंगे?",
        "ta": "மன்னிக்கவும், என்னால் தள்ளுபடி, பணத்தைத் திருப்புதல் அல்லது இலவசப் பொருட்கள் வழங்க முடியாது. அதே விலையில் "
              "மீண்டும் டெலிவரி பதிவு செய்யலாம், அல்லது ஆர்டரை விற்பனையாளருக்குத் திருப்பி அனுப்பலாம். எது வேண்டும்?",
    },
    "no_promise_slot": {
        "en": "Sorry, I'm not able to offer discounts, refunds or freebies. I can book another delivery attempt at the same "
              "price. Which day and time suits you?",
        "hinglish": "Maaf kijiye, main discount, refund ya free cheezein nahi de sakta. Main usi price par dobara delivery "
                    "book kar sakta hoon. Kaunsa din aur samay theek rahega?",
        "hi": "माफ़ कीजिए, मैं छूट, रिफंड या मुफ़्त चीज़ें नहीं दे सकता। मैं उसी कीमत पर दोबारा डिलीवरी बुक कर सकता हूँ। कौन सा दिन "
              "और समय ठीक रहेगा?",
        "ta": "மன்னிக்கவும், என்னால் தள்ளுபடி, பணத்தைத் திருப்புதல் அல்லது இலவசப் பொருட்கள் வழங்க முடியாது. அதே விலையில் "
              "மீண்டும் டெலிவரி பதிவு செய்யலாம். எந்த நாள் மற்றும் நேரம் வசதி?",
    },
    "redirect": {
        "en": "I can only help with your {brand} delivery ({item}). Please tell me what you'd like: {options}.",
        "hinglish": "Main sirf aapki {brand} delivery ({item}) mein madad kar sakta hoon. Bataiye aap kya chahte hain: "
                    "{options}.",
        "hi": "मैं केवल आपकी {brand} डिलीवरी ({item}) में मदद कर सकता हूँ। बताइए आप क्या चाहते हैं: {options}।",
        "ta": "உங்கள் {brand} டெலிவரி ({item}) தொடர்பாக மட்டுமே என்னால் உதவ முடியும். என்ன வேண்டும் என்று சொல்லுங்கள்: "
              "{options}.",
    },
    "clarify": {
        "en": "Sorry, I didn't get that. Please tell me one of: {options}.",
        "hinglish": "Maaf kijiye, mujhe samajh nahi aaya. Kripya bataiye: {options}.",
        "hi": "माफ़ कीजिए, मुझे समझ नहीं आया। कृपया बताइए: {options}।",
        "ta": "மன்னிக்கவும், புரியவில்லை. தயவுசெய்து சொல்லுங்கள்: {options}.",
    },
    "reminder": {
        "en": "Hi {name}, just checking in on your {brand} order ({item}). When should we deliver? Reply with a day and time "
              "(morning, afternoon or evening). Reply STOP to stop messages.",
        "hinglish": "Namaste {name}, aapke {brand} order ({item}) ke baare mein yaad dila rahe hain. Hum kab deliver karein? "
                    "Din aur samay (subah, dopahar ya shaam) bataiye. Message band karne ke liye STOP likhiye.",
        "hi": "नमस्ते {name}, आपके {brand} ऑर्डर ({item}) के बारे में याद दिला रहे हैं। हम कब डिलीवर करें? दिन और समय (सुबह, "
              "दोपहर या शाम) बताइए। संदेश बंद करने के लिए STOP लिखिए।",
        "ta": "வணக்கம் {name}, உங்கள் {brand} ஆர்டரை ({item}) நினைவூட்டுகிறோம். எப்போது டெலிவரி செய்யலாம்? நாள் மற்றும் நேரத்தை "
              "(காலை, மதியம் அல்லது மாலை) தெரிவிக்கவும். செய்திகளை நிறுத்த STOP என்று அனுப்பவும்.",
    },
    "thanks_ack": {
        "en": "You're welcome! Message me here if you need anything else for this delivery.",
        "hinglish": "Aapka swagat hai! Is delivery ke liye kuch aur chahiye toh yahin message kijiye.",
        "hi": "आपका स्वागत है! इस डिलीवरी के लिए कुछ और चाहिए तो यहीं संदेश कीजिए।",
        "ta": "வரவேற்கிறோம்! இந்த டெலிவரிக்கு வேறு ஏதாவது வேண்டுமானால் இங்கே செய்தி அனுப்புங்கள்.",
    },
    "anything_else": {
        "en": "Your request is done. If you need something else for this delivery, such as a new day and time, tell me here.",
        "hinglish": "Aapka kaam ho gaya hai. Is delivery ke liye kuch aur chahiye, jaise nayi din aur samay, toh yahin bataiye.",
        "hi": "आपका काम हो गया है। इस डिलीवरी के लिए कुछ और चाहिए, जैसे नया दिन और समय, तो यहीं बताइए।",
        "ta": "உங்கள் கோரிக்கை முடிந்தது. இந்த டெலிவரிக்கு வேறு ஏதாவது வேண்டுமானால், உதாரணமாக புதிய நாள் மற்றும் நேரம், "
              "இங்கே சொல்லுங்கள்.",
    },
    "write_failed": {
        "en": "Sorry, I couldn't complete that right now. I've passed it to our support team and they will follow up.",
        "hinglish": "Maaf kijiye, abhi yeh poora nahi ho paaya. Maine hamari support team ko bata diya hai, woh aapse sampark "
                    "karenge.",
        "hi": "माफ़ कीजिए, अभी यह पूरा नहीं हो पाया। मैंने हमारी सपोर्ट टीम को बता दिया है, वे आपसे संपर्क करेंगे।",
        "ta": "மன்னிக்கவும், இப்போது இதை முடிக்க முடியவில்லை. எங்கள் ஆதரவு குழுவிடம் தெரிவித்துவிட்டேன், அவர்கள் தொடர்பு "
              "கொள்வார்கள்.",
    },
    "write_pending": {
        "en": "Thanks, I've noted your request. It's being confirmed with the courier and you'll get an update shortly.",
        "hinglish": "Shukriya, maine aapka request note kar liya hai. Courier ke saath confirm ho raha hai, aapko jaldi update "
                    "milega.",
        "hi": "धन्यवाद, मैंने आपका अनुरोध दर्ज कर लिया है। कूरियर के साथ पुष्टि हो रही है, आपको जल्द अपडेट मिलेगा।",
        "ta": "நன்றி, உங்கள் கோரிக்கையைப் பதிவு செய்துள்ளேன். கூரியருடன் உறுதிப்படுத்தப்படுகிறது, விரைவில் தகவல் கிடைக்கும்.",
    },
}

# --------------------------------------------------------------------------- tone

TONES = ("friendly", "formal")
# A formal brand greets with respect and drops the chatty phrases. Everything else is the same in both tones.
_GREETING = {
    "en": ("Hi {name},", "Dear {name},"), "hinglish": ("Namaste {name},", "Namaste {name} ji,"),
    "hi": ("नमस्ते {name},", "नमस्ते {name} जी,"), "ta": ("வணக்கம் {name},", "வணக்கம் {name} அவர்களே,"),
}
FORMAL: dict[str, dict[str, str]] = {
    "reattempt_ok": {
        "en": "Your delivery is confirmed for {date}, {slot}. Kindly keep your phone nearby.",
        "hinglish": "Aapki delivery {date}, {slot} ke liye confirm ho gayi hai. Kripya apna phone paas rakhiye.",
        "hi": "आपकी डिलीवरी {date}, {slot} के लिए पक्की हो गई है। कृपया अपना फ़ोन पास रखिए।",
        "ta": "உங்கள் டெலிவரி {date}, {slot} அன்று உறுதி செய்யப்பட்டுள்ளது. தயவுசெய்து உங்கள் தொலைபேசியை அருகில் வைத்திருக்கவும்.",
    },
    "declined": {
        "en": "Understood, nothing has been changed. Please let us know how you would like to proceed: {options}.",
        "hinglish": "Theek hai, kuch badla nahi gaya hai. Kripya bataiye aap kya chahenge: {options}.",
        "hi": "ठीक है, कुछ नहीं बदला गया है। कृपया बताइए आप क्या चाहेंगे: {options}।",
        "ta": "சரி, எதுவும் மாற்றப்படவில்லை. நீங்கள் விரும்புவதைத் தயவுசெய்து தெரிவிக்கவும்: {options}.",
    },
    "thanks_ack": {
        "en": "Thank you. Please write to us here if you need anything further for this delivery.",
        "hinglish": "Dhanyavaad. Is delivery ke liye kuch aur chahiye toh kripya yahin likhiye.",
        "hi": "धन्यवाद। इस डिलीवरी के लिए कुछ और चाहिए तो कृपया यहीं लिखिए।",
        "ta": "நன்றி. இந்த டெலிவரிக்கு வேறு உதவி தேவைப்பட்டால் தயவுசெய்து இங்கே எழுதவும்.",
    },
}

_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def placeholders(key: str, lang: str) -> set[str]:
    return set(_PLACEHOLDER.findall(T[key][lang]))


def render(key: str, lang: str, /, *, tone: str = "friendly", **params: object) -> str:
    """Render template ``key`` in ``lang`` (unknown languages fall back to English)."""
    lang = lang if lang in LANGS else "en"
    text = T[key][lang]
    if tone == "formal":
        text = FORMAL.get(key, T[key])[lang].replace(*_GREETING[lang])
    return text.format_map(_Safe(params))


class _Safe(dict):
    def __missing__(self, key: str) -> str:  # a missing parameter must never crash a customer reply
        return ""

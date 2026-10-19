"""NSE holiday-master responses for 2024, copied from the live API (CM and FO lists match)."""

import json

TRADING_2024 = [
    ("22-Jan-2024", "Special Holiday"),
    ("26-Jan-2024", "Republic Day"),
    ("02-Mar-2024", "Special Live Trading"),
    ("08-Mar-2024", "Mahashivratri"),
    ("25-Mar-2024", "Holi"),
    ("29-Mar-2024", "Good Friday"),
    ("11-Apr-2024", "Id-Ul-Fitr (Ramadan Eid)"),
    ("14-Apr-2024", "Dr. Baba Saheb Ambedkar Jayanti"),
    ("17-Apr-2024", "Shri Ram Navmi"),
    ("21-Apr-2024", "Shri Mahavir Jayanti"),
    ("01-May-2024", "Maharashtra Day"),
    ("20-May-2024", "General Parliamentary Elections"),
    ("17-Jun-2024", "Bakri Id"),
    ("17-Jul-2024", "Moharram"),
    ("15-Aug-2024", "Independence Day"),
    ("07-Sep-2024", "Ganesh Chaturthi"),
    ("02-Oct-2024", "Mahatma Gandhi Jayanti"),
    ("12-Oct-2024", "Dussehra"),
    ("02-Nov-2024", "Balipratipada"),
    ("15-Nov-2024", "Prakash Gurpurb Sri Guru Nanak Dev"),
    ("20-Nov-2024", "Assembly Elections in Maharashtra"),
    ("25-Dec-2024", "Christmas"),
]
CLEARING_2024 = [
    ("22-Jan-2024", "Special Holiday"),
    ("26-Jan-2024", "Republic Day"),
    ("19-Feb-2024", "Chhatrapati Shivaji Maharaj Jayanti"),
    ("08-Mar-2024", "Mahashivratri"),
    ("25-Mar-2024", "Holi"),
    ("29-Mar-2024", "Good Friday"),
    ("01-Apr-2024", "Annual Bank closing"),
    ("09-Apr-2024", "Gudi Padwa"),
    ("11-Apr-2024", "Id-Ul-Fitr (Ramadan Eid)"),
    ("17-Apr-2024", "Ram Navami"),
    ("01-May-2024", "Maharashtra Day"),
    ("20-May-2024", "General Parliamentary Elections"),
    ("23-May-2024", "Buddha Pournima"),
    ("17-Jun-2024", "Bakri Eid"),
    ("17-Jul-2024", "Moharram"),
    ("15-Aug-2024", "Independence Day/ Parsi New Year"),
    ("16-Sep-2024", "Eid-e-Milad"),
    ("18-Sep-2024", "Eid-e-Milad"),
    ("02-Oct-2024", "Mahatma Gandhi Jayanti"),
    ("01-Nov-2024", "Diwali-Laxmi Pujan"),
    ("15-Nov-2024", "Prakash Gurpurb Sri Guru Nanak Dev"),
    ("20-Nov-2024", "Assembly Elections in Maharashtra"),
    ("25-Dec-2024", "Christmas"),
]


def master_json(rows, *, segments=("CM", "FO"), extra_segment="CBM") -> bytes:
    """Encode rows the way NSE does, including an unrelated segment the parser must ignore."""
    entries = [
        {
            "tradingDate": day,
            "weekDay": "",
            "description": text,
            "morning_session": None,
            "evening_session": None,
            "Sr_no": number,
        }
        for number, (day, text) in enumerate(rows, start=1)
    ]
    document = {segment: entries for segment in segments}
    document[extra_segment] = entries[:1]
    return json.dumps(document).encode()

"""Indonesia statutory module — pass-through.

PTHIT's pay file already carries PPh 21 (TER method, or Article 17 annualised
for leavers) and every BPJS part (TK JHT/JP, Kesehatan; employee and
employer, with the wage ceilings applied), computed by finance in the file
itself. app.services.parser._parse_employee_id reads those figures as they
are; nothing is recomputed here, the same as Nepal (statutory/np.py).
"""


def enrich(entities, airtable_list=None, period=None) -> None:
    return None

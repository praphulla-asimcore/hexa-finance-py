"""fetch_accounts reads every account class, because Zoho's plain list is
not complete (28 Dec 2026: Hexa Nepal's Client Meals – Reimbursable)."""
import asyncio

from app.services import zoho


def _acct(i, name, typ, active=True):
    return {"account_id": i, "account_name": name, "account_type": typ, "account_code": "", "is_active": active}


PLAIN = [_acct("1", "Cash", "cash"), _acct("2", "Rent", "expense")]
EXPENSE_P1 = [_acct("2", "Rent", "expense"), _acct("3", "Client Meals – Reimbursable", "expense")]
EXPENSE_P2 = [_acct("4", "Travel", "expense"), _acct("5", "Old account", "expense", active=False)]


class _Resp:
    def __init__(self, data):
        self._d = data

    def json(self):
        return self._d


class _Client:
    calls = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, headers=None, params=None):
        _Client.calls.append(dict(params))
        f, page = params.get("filter_by"), params["page"]
        if f is None:
            rows, more = PLAIN, False                    # the plain list stops short
        elif f == "AccountType.Expense":
            rows, more = (EXPENSE_P1, True) if page == 1 else (EXPENSE_P2, False)
        else:
            rows, more = [], False
        return _Resp({"code": 0, "chartofaccounts": rows, "page_context": {"has_more_page": more}})


def test_fetch_accounts_reads_every_class_and_page(monkeypatch):
    async def token():
        return "t"
    monkeypatch.setattr(zoho, "get_access_token", token)
    monkeypatch.setattr(zoho.httpx, "AsyncClient", _Client)
    _Client.calls = []
    accts = asyncio.run(zoho.fetch_accounts("804163623"))
    names = [a["name"] for a in accts]
    assert names == ["Cash", "Rent", "Client Meals – Reimbursable", "Travel"]     # merged, no repeats, no inactive
    assert {c.get("filter_by") for c in _Client.calls} == {None, *zoho.ACCOUNT_CLASSES}
    assert [c["page"] for c in _Client.calls if c.get("filter_by") == "AccountType.Expense"] == [1, 2]

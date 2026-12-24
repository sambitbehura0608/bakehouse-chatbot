"""Tests for the Bakehouse backend API.

These tests inject a fake WorkspaceClient, so they run in CI without any
Databricks credentials and never touch real data.
"""

import pytest
from databricks.sdk.service.sql import StatementState
from fastapi.testclient import TestClient

import app as backend


class _Col:
    def __init__(self, name):
        self.name = name


class _Manifest:
    def __init__(self, cols):
        # Mirror the real SDK: columns live under manifest.schema.columns
        from types import SimpleNamespace
        self.schema = SimpleNamespace(columns=[SimpleNamespace(name=c) for c in cols])


class _Err:
    def __init__(self, message):
        self.message = message


class _Status:
    def __init__(self, state=StatementState.SUCCEEDED, error=None):
        self.state = state
        self.error = error


class _Result:
    def __init__(self, rows):
        self.data_array = rows


class _Resp:
    def __init__(self, cols, rows, state=StatementState.SUCCEEDED, error=None):
        self.status = _Status(state, error)
        self.manifest = _Manifest(cols)
        self.result = _Result(rows)


class _Text:
    def __init__(self, content):
        self.content = content


class _Query:
    def __init__(self, query, description):
        self.query = query
        self.description = description


class _Att:
    def __init__(self, text=None, query=None):
        self.text = text
        self.query = query


class _Msg:
    def __init__(self, conversation_id, attachments):
        self.conversation_id = conversation_id
        self.attachments = attachments


class FakeStatementExecution:
    def __init__(self, mode="ok"):
        self.mode = mode
        self.calls = []

    def execute_statement(self, warehouse_id=None, statement=None, wait_timeout=None):
        self.calls.append(statement)
        if self.mode == "error":
            return _Resp(["x"], [], state=StatementState.FAILED, error=_Err("Synthetic warehouse failure"))
        if "DISTINCT CAST(franchiseID" in statement:
            return _Resp(["franchiseID"], [["3000015"]])
        if "sales_franchises" in statement:
            return _Resp(
                ["franchiseID", "name", "city", "country"],
                [["3000015", "Butter Babies", "Miami", "US"]],
            )
        if "DISTINCT product" in statement:
            return _Resp(["product"], [["Outback Oatmeal"], ["Pearly Pies"]])
        if "MIN(DATE" in statement:
            return _Resp(["min_date", "max_date"], [["2024-05-01", "2024-05-17"]])
        if "GROUP BY 1 ORDER BY 1" in statement:
            return _Resp(["day", "total"], [["2024-05-01", "100"], ["2024-05-02", "150"]])
        if "ORDER BY total DESC LIMIT 5" in statement:
            return _Resp(["product", "total"], [["Pearly Pies", "200"], ["Outback Oatmeal", "120"]])
        if "ORDER BY dateTime" in statement:
            return _Resp(
                ["dateTime", "franchiseID", "product", "quantity", "unitPrice", "totalPrice", "paymentMethod"],
                [["2024-05-01 10:00:00", "3000015", "Pearly Pies", "2", "25.0", "50.0", "visa"]],
            )
        if "SUM(totalPrice)" in statement:
            if "2024-05-02" in statement:  # previous-window query for the compare test
                return _Resp(["total_sales", "order_count"], [["615.0", "5"]])
            return _Resp(["total_sales", "order_count"], [["1234.5", "7"]])
        return _Resp(["x"], [["1"]])


class FakeGenie:
    def __init__(self):
        self.last_content = None
        self.last_conversation_id = None

    def start_conversation_and_wait(self, space_id=None, content=None):
        self.last_content = content
        return _Msg("conv-123", [_Att(_Text("The answer is 42."), _Query("SELECT 1", "A check"))])

    def create_message_and_wait(self, space_id=None, conversation_id=None, content=None):
        self.last_content = content
        self.last_conversation_id = conversation_id
        return _Msg(conversation_id, [_Att(_Text("Follow-up answer."), None)])


class FakeWorkspaceClient:
    def __init__(self, mode="ok"):
        self.statement_execution = FakeStatementExecution(mode)
        self.genie = FakeGenie()


@pytest.fixture()
def client(monkeypatch):
    fake = FakeWorkspaceClient()
    monkeypatch.setattr(backend, "w", fake)
    monkeypatch.setattr(backend, "_meta_cache", None)
    return TestClient(backend.app), fake


def test_me_returns_forwarded_email(client):
    c, _ = client
    r = c.get("/api/me", headers={"X-Forwarded-Email": "analyst@corp.com"})
    assert r.status_code == 200
    assert r.json() == {"email": "analyst@corp.com"}


def test_me_defaults_when_no_header(client):
    c, _ = client
    assert c.get("/api/me").json()["email"] == "local-user"


def test_total_sales_computes_from_warehouse(client):
    c, _ = client
    r = c.post("/api/total-sales", json={"store_id": "3000015"})
    body = r.json()
    assert r.status_code == 200
    assert body["ok"] is True
    assert body["total_sales"] == 1234.5
    assert body["order_count"] == 7
    assert body["context"]["store_id"] == "3000015"


def test_total_sales_applies_all_filters(client):
    c, fake = client
    c.post(
        "/api/total-sales",
        json={"store_id": "3000015", "sku": "Pearly Pies", "min_date": "2024-05-01", "max_date": "2024-05-17"},
    )
    sql = fake.statement_execution.calls[0]  # first call is the current-window totals query
    assert "franchiseID = '3000015'" in sql
    assert "product = 'Pearly Pies'" in sql
    assert "DATE(dateTime) >= '2024-05-01'" in sql
    assert "DATE(dateTime) <= '2024-05-17'" in sql


def test_total_sales_reports_warehouse_error(client, monkeypatch):
    c, fake = client
    fake.statement_execution.mode = "error"
    r = c.post("/api/total-sales", json={})
    body = r.json()
    assert body["ok"] is False
    assert "Synthetic warehouse failure" in body["error"]


def test_meta_returns_franchises_products_range(client):
    c, fake = client
    r = c.get("/api/meta")
    body = r.json()
    assert body["franchises"][0]["franchiseID"] == "3000015"
    assert "Pearly Pies" in body["products"]
    assert body["date_range"] == {"min_date": "2024-05-01", "max_date": "2024-05-17"}
    assert len(fake.statement_execution.calls) == 4  # ids, enrichment, products, range


def test_meta_is_cached(client):
    c, fake = client
    c.get("/api/meta")
    assert len(fake.statement_execution.calls) == 4  # ids, enrichment, products, range
    c.get("/api/meta")
    assert len(fake.statement_execution.calls) == 4  # ids, enrichment, products, range  # no new queries on second call


def test_chat_starts_new_conversation_with_context_prefix(client):
    c, fake = client
    r = c.post(
        "/api/chat",
        json={
            "message": "What is my best seller?",
            "context": {
                "store_id": "3000015", "sku": "Pearly Pies", "min_date": "2024-05-01", "max_date": "2024-05-17"
            },
        },
    )
    body = r.json()
    assert body["ok"] is True
    assert body["conversation_id"] == "conv-123"
    assert body["sql"] == "SELECT 1"
    assert fake.genie.last_content.startswith("[Context from initial filter:")
    assert "franchiseID=3000015" in fake.genie.last_content


def test_chat_continues_existing_conversation(client):
    c, fake = client
    r = c.post("/api/chat", json={"message": "and the worst?", "conversation_id": "conv-42"})
    body = r.json()
    assert body["ok"] is True
    assert body["conversation_id"] == "conv-42"
    assert fake.genie.last_conversation_id == "conv-42"
    assert not fake.genie.last_content.startswith("[Context")


def test_frontend_is_served(client):
    c, _ = client
    r = c.get("/")
    assert r.status_code == 200
    assert "Bakehouse" in r.text


def test_health(client):
    c, _ = client
    assert c.get("/api/health").json() == {"status": "ok"}


def test_total_sales_includes_previous_window(client):
    c, fake = client
    r = c.post("/api/total-sales", json={
        "store_id": "3000015", "sku": "Pearly Pies", "min_date": "2024-05-10", "max_date": "2024-05-17",
    })
    body = r.json()
    assert body["ok"] is True
    assert body["prev_min_date"] == "2024-05-02"
    assert body["prev_max_date"] == "2024-05-09"
    assert body["prev_total_sales"] == 615.0
    assert body["change_pct"] == round((1234.5 - 615.0) / 615.0 * 100, 1)


def test_visuals_returns_trend_and_top_products(client):
    c, fake = client
    r = c.post("/api/visuals", json={
        "store_id": "3000015", "sku": "", "min_date": "2024-05-01", "max_date": "2024-05-12",
    })
    body = r.json()
    assert body["ok"] is True
    assert body["trend"][0]["day"] == "2024-05-01"
    assert float(body["trend"][1]["total"]) == 150.0
    assert body["top_products"][0]["product"] == "Pearly Pies"


def test_export_csv(client):
    c, fake = client
    r = c.get("/api/export", params={"store_id": "3000015", "min_date": "2024-05-01", "max_date": "2024-05-17"})
    assert r.status_code == 200
    assert "text/csv" in r.headers["content-type"]
    assert "franchiseID" in r.text
    assert "Pearly Pies" in r.text

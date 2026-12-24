import os
from pathlib import Path
from typing import Optional

from databricks.sdk import WorkspaceClient
from databricks.sdk.service.sql import StatementState
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

# Configurable via environment variables (see app.yaml); defaults match this workspace.
WAREHOUSE_ID = os.getenv("WAREHOUSE_ID", "b5222af40072b535")
GENIE_SPACE_ID = os.getenv("GENIE_SPACE_ID", "01f1ff708b891b70a235a52931a16fb4")
FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"

w = None  # constructed lazily so tests can inject a fake client


def get_w():
    global w
    if w is None:
        w = WorkspaceClient()
    return w


app = FastAPI(title="Bakehouse Sales Chatbot")

_meta_cache = None


class SalesFilterRequest(BaseModel):
    store_id: Optional[str] = ""
    sku: Optional[str] = ""
    min_date: Optional[str] = ""
    max_date: Optional[str] = ""


class ChatRequest(BaseModel):
    message: str
    conversation_id: Optional[str] = None
    context: Optional[dict] = None


def run_query(sql: str):
    """Execute a statement and return rows as a list of dicts (string values)."""
    resp = get_w().statement_execution.execute_statement(
        warehouse_id=WAREHOUSE_ID, statement=sql, wait_timeout="30s"
    )
    if resp.status.state != StatementState.SUCCEEDED:
        err = resp.status.error.message if resp.status.error else str(resp.status.state)
        raise RuntimeError(f"Query failed: {err}")
    schema = resp.manifest.schema
    cols = [c.name for c in (schema.columns or []) if c.name] if schema else []
    rows = resp.result.data_array or []
    return [dict(zip(cols, row)) for row in rows]


def format_genie_message(msg):
    """Return (text, sql): the narrative answer plus the optional Genie SQL query."""
    parts = []
    sql = None
    if msg.attachments:
        for att in msg.attachments:
            if att.text and att.text.content:
                parts.append(att.text.content)
            if att.query and att.query.query:
                sql = att.query.query
            if att.query and att.query.description:
                parts.append(att.query.description)
    text = "\n\n".join(parts) if parts else "Done (no text returned by Genie)."
    return text, sql


@app.get("/")
def serve_frontend():
    """Serve the React UI."""
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/api/health")
def health():
    """Liveness probe for monitoring."""
    return {"status": "ok"}


@app.get("/api/me")
def whoami(request: Request):
    """Identity used to scope saved sessions."""
    return {"email": request.headers.get("X-Forwarded-Email") or "local-user"}


@app.get("/api/meta")
def get_meta():
    """Franchises, products and sales date range for the UI pickers (cached per process)."""
    global _meta_cache
    try:
        _load_meta()
    except Exception as e:
        return {"error": str(e)}
    return _meta_cache


def _load_meta():
    global _meta_cache
    if _meta_cache is None:
        # Options are derived from sales_transactions, the table the app is
        # guaranteed to read; franchise details are best-effort enrichment.
        rows = run_query(
            "SELECT DISTINCT CAST(franchiseID AS STRING) AS franchiseID "
            "FROM samples.bakehouse.sales_transactions ORDER BY franchiseID"
        )
        franchises = [
            {"franchiseID": r["franchiseID"], "name": "", "city": "", "country": ""}
            for r in rows
        ]
        try:
            details = run_query(
                "SELECT CAST(f.franchiseID AS STRING) AS franchiseID, f.name, f.city, f.country "
                "FROM samples.bakehouse.sales_franchises f "
                "WHERE f.franchiseID IN (SELECT DISTINCT franchiseID FROM samples.bakehouse.sales_transactions)"
            )
            dmap = {d["franchiseID"]: d for d in details}
            for fr in franchises:
                d = dmap.get(fr["franchiseID"])
                if d:
                    fr["name"] = d["name"] or ""
                    fr["city"] = d["city"] or ""
                    fr["country"] = d["country"] or ""
        except Exception:
            pass  # enrichment is optional; IDs alone still populate the dropdown
        products = [
            r["product"]
            for r in run_query("SELECT DISTINCT product FROM samples.bakehouse.sales_transactions ORDER BY product")
        ]
        rng = run_query(
            "SELECT CAST(MIN(DATE(dateTime)) AS STRING) AS min_date, "
            "CAST(MAX(DATE(dateTime)) AS STRING) AS max_date "
            "FROM samples.bakehouse.sales_transactions"
        )[0]
        _meta_cache = {"franchises": franchises, "products": products, "date_range": rng}




def _context(req: SalesFilterRequest):
    return {
        "store_id": req.store_id or "All",
        "sku": req.sku or "All",
        "min_date": req.min_date or "Any",
        "max_date": req.max_date or "Any",
    }


@app.post("/api/total-sales")
def get_total_sales(req: SalesFilterRequest):
    """Run exact SQL for the structured input window."""
    filters = ["1=1"]
    if req.store_id and req.store_id.strip():
        filters.append(f"franchiseID = '{req.store_id.strip()}'")
    if req.sku and req.sku.strip():
        filters.append(f"product = '{req.sku.strip()}'")
    if req.min_date and req.min_date.strip():
        filters.append(f"DATE(dateTime) >= '{req.min_date.strip()}'")
    if req.max_date and req.max_date.strip():
        filters.append(f"DATE(dateTime) <= '{req.max_date.strip()}'")

    where_clause = " AND ".join(filters)
    sql = f"""
        SELECT
            COALESCE(SUM(totalPrice), 0) AS total_sales,
            COUNT(*) AS order_count
        FROM samples.bakehouse.sales_transactions
        WHERE {where_clause}
    """
    try:
        resp = get_w().statement_execution.execute_statement(
            warehouse_id=WAREHOUSE_ID, statement=sql, wait_timeout="30s"
        )
    except Exception as e:
        return {"ok": False, "error": str(e)}

    if resp.status.state != StatementState.SUCCEEDED:
        err_msg = resp.status.error.message if resp.status.error else str(resp.status.state)
        return {"ok": False, "error": err_msg}

    rows = resp.result.data_array or []
    if not rows:
        return {"ok": True, "total_sales": 0.0, "order_count": 0, "context": _context(req)}

    total_sales = float(rows[0][0]) if rows[0][0] is not None else 0.0
    order_count = int(rows[0][1]) if rows[0][1] is not None else 0
    return {"ok": True, "total_sales": total_sales, "order_count": order_count, "context": _context(req)}


@app.post("/api/chat")
def chat_with_genie(req: ChatRequest):
    """Send follow-up questions to the Bakehouse Genie agent."""
    try:
        client = get_w()
        if not req.conversation_id:
            ctx_prefix = ""
            if req.context:
                ctx_prefix = (
                    "[Context from initial filter:"
                    f" franchiseID={req.context.get('store_id', 'All')},"
                    f" product={req.context.get('sku', 'All')}, date"
                    f" range={req.context.get('min_date', 'Any')} to"
                    f" {req.context.get('max_date', 'Any')}]\n\n"
                )
            response = client.genie.start_conversation_and_wait(
                space_id=GENIE_SPACE_ID, content=ctx_prefix + req.message
            )
            conv_id = response.conversation_id
        else:
            response = client.genie.create_message_and_wait(
                space_id=GENIE_SPACE_ID,
                conversation_id=req.conversation_id,
                content=req.message,
            )
            conv_id = req.conversation_id

        text, sql = format_genie_message(response)
        return {"ok": True, "reply": text, "sql": sql, "conversation_id": conv_id}
    except Exception as e:
        return {"ok": False, "error": str(e)}


if __name__ == "__main__":
    import os

    import uvicorn

    port = int(os.environ.get("DATABRICKS_APP_PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)

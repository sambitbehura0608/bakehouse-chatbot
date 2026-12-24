import csv
import io
import os
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from databricks.sdk import WorkspaceClient
from databricks.sdk.service.sql import StatementState
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, Response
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




def _sql_str(value):
    """Escape a user-supplied value for safe interpolation into a SQL string literal."""
    return str(value).replace("'", "''").strip()


def _filters_where(store_id, sku, min_date, max_date):
    """Build the WHERE clause shared by total-sales, visuals and export."""
    filters = ["1=1"]
    if store_id and store_id.strip():
        filters.append(f"franchiseID = '{_sql_str(store_id)}'")
    if sku and sku.strip():
        filters.append(f"product = '{_sql_str(sku)}'")
    if min_date and min_date.strip():
        filters.append(f"DATE(dateTime) >= '{_sql_str(min_date)}'")
    if max_date and max_date.strip():
        filters.append(f"DATE(dateTime) <= '{_sql_str(max_date)}'")
    return " AND ".join(filters)


def _context(req: SalesFilterRequest):
    return {
        "store_id": req.store_id or "All",
        "sku": req.sku or "All",
        "min_date": req.min_date or "Any",
        "max_date": req.max_date or "Any",
    }


@app.post("/api/total-sales")
def get_total_sales(req: SalesFilterRequest):
    """Run exact SQL for the structured input window, with previous-window comparison."""
    where_clause = _filters_where(req.store_id, req.sku, req.min_date, req.max_date)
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

    out = {"ok": True, "total_sales": total_sales, "order_count": order_count, "context": _context(req)}

    # Previous equal-length window, same filters (only when both dates are valid).
    try:
        d_min = date.fromisoformat(req.min_date.strip())
        d_max = date.fromisoformat(req.max_date.strip())
    except (ValueError, AttributeError):
        return out
    length = (d_max - d_min).days + 1
    prev_max = d_min - timedelta(days=1)
    prev_min = prev_max - timedelta(days=length - 1)
    prev_where = _filters_where(req.store_id, req.sku, prev_min.isoformat(), prev_max.isoformat())
    prev_sql = f"""
        SELECT COALESCE(SUM(totalPrice), 0) AS total_sales, COUNT(*) AS order_count
        FROM samples.bakehouse.sales_transactions
        WHERE {prev_where}
    """
    try:
        prev_resp = get_w().statement_execution.execute_statement(
            warehouse_id=WAREHOUSE_ID, statement=prev_sql, wait_timeout="30s"
        )
        if prev_resp.status.state == StatementState.SUCCEEDED:
            prev_rows = prev_resp.result.data_array or []
            if prev_rows:
                prev_total = float(prev_rows[0][0] or 0)
                prev_orders = int(prev_rows[0][1] or 0)
                out["prev_total_sales"] = prev_total
                out["prev_order_count"] = prev_orders
                out["prev_min_date"] = prev_min.isoformat()
                out["prev_max_date"] = prev_max.isoformat()
                out["change_pct"] = round((total_sales - prev_total) / prev_total * 100, 1) if prev_total > 0 else None
    except Exception:
        pass  # comparison is best-effort; the headline numbers still stand
    return out


@app.post("/api/visuals")
def get_visuals(req: SalesFilterRequest):
    """Direct SQL for the session charts: daily trend and top products (no Genie round-trip)."""
    where_clause = _filters_where(req.store_id, req.sku, req.min_date, req.max_date)
    try:
        trend = run_query(f"""
            SELECT CAST(DATE(dateTime) AS STRING) AS day, SUM(totalPrice) AS total
            FROM samples.bakehouse.sales_transactions
            WHERE {where_clause}
            GROUP BY 1 ORDER BY 1
        """)
        top = run_query(f"""
            SELECT product, SUM(totalPrice) AS total
            FROM samples.bakehouse.sales_transactions
            WHERE {where_clause}
            GROUP BY product ORDER BY total DESC LIMIT 5
        """)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    return {
        "ok": True,
        "trend": [{"day": r["day"], "total": float(r["total"] or 0)} for r in trend],
        "top_products": [{"product": r["product"], "total": float(r["total"] or 0)} for r in top],
    }


@app.get("/api/export")
def export_csv(store_id: str = "", sku: str = "", min_date: str = "", max_date: str = ""):
    """Download the filtered window's transactions as CSV."""
    where_clause = _filters_where(store_id, sku, min_date, max_date)
    try:
        rows = run_query(f"""
            SELECT CAST(dateTime AS STRING) AS dateTime,
                   CAST(franchiseID AS STRING) AS franchiseID,
                   product, quantity, unitPrice, totalPrice, paymentMethod
            FROM samples.bakehouse.sales_transactions
            WHERE {where_clause}
            ORDER BY dateTime
        """)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["dateTime", "franchiseID", "product", "quantity", "unitPrice", "totalPrice", "paymentMethod"])
    for r in rows:
        writer.writerow([r.get("dateTime"), r.get("franchiseID"), r.get("product"), r.get("quantity"),
                         r.get("unitPrice"), r.get("totalPrice"), r.get("paymentMethod")])
    filename = f"bakehouse_{(min_date or 'all')}_to_{(max_date or 'all')}.csv"
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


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

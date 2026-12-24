from pathlib import Path
from typing import Optional

from databricks.sdk import WorkspaceClient
from databricks.sdk.service.sql import StatementState
from fastapi import FastAPI
from fastapi.responses import FileResponse
from pydantic import BaseModel

# Your exact Databricks IDs
WAREHOUSE_ID = "b5222af40072b535"
GENIE_SPACE_ID = "01f1ff708b891b70a235a52931a16fb4"

w = WorkspaceClient()
app = FastAPI(title="Bakehouse React + FastAPI Chatbot")


class SalesFilterRequest(BaseModel):
  store_id: Optional[str] = ""
  sku: Optional[str] = ""
  min_date: Optional[str] = ""
  max_date: Optional[str] = ""


class ChatRequest(BaseModel):
  message: str
  conversation_id: Optional[str] = None
  context: Optional[dict] = None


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
  return FileResponse(Path(__file__).parent / "index.html")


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

  resp = w.statement_execution.execute_statement(
      warehouse_id=WAREHOUSE_ID,
      statement=sql,
      wait_timeout="30s",
  )

  if resp.status.state != StatementState.SUCCEEDED:
    err_msg = (
        resp.status.error.message
        if resp.status.error
        else str(resp.status.state)
    )
    return {"ok": False, "error": err_msg}

  rows = resp.result.data_array or []
  if not rows:
    return {
        "ok": True,
        "total_sales": 0.0,
        "order_count": 0,
        "context": {
            "store_id": req.store_id or "All",
            "sku": req.sku or "All",
            "min_date": req.min_date or "Any",
            "max_date": req.max_date or "Any",
        },
    }

  total_sales = float(rows[0][0]) if rows[0][0] is not None else 0.0
  order_count = int(rows[0][1]) if rows[0][1] is not None else 0
  return {
      "ok": True,
      "total_sales": total_sales,
      "order_count": order_count,
      "context": {
          "store_id": req.store_id or "All",
          "sku": req.sku or "All",
          "min_date": req.min_date or "Any",
          "max_date": req.max_date or "Any",
      },
  }


@app.post("/api/chat")
def chat_with_genie(req: ChatRequest):
  """Send follow-up questions to Bakehouse Genie Agent."""
  try:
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
      response = w.genie.start_conversation_and_wait(
          space_id=GENIE_SPACE_ID,
          content=ctx_prefix + req.message,
      )
      conv_id = response.conversation_id
    else:
      response = w.genie.create_message_and_wait(
          space_id=GENIE_SPACE_ID,
          conversation_id=req.conversation_id,
          content=req.message,
      )
      conv_id = req.conversation_id

    text, sql = format_genie_message(response)
    return {
        "ok": True,
        "reply": text,
        "sql": sql,
        "conversation_id": conv_id,
    }
  except Exception as e:
    return {"ok": False, "error": str(e)}
  

if __name__ == "__main__":
    import os
    import uvicorn

    port = int(os.environ.get("DATABRICKS_APP_PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
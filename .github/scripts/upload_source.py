#!/usr/bin/env python3
"""Upload the checked-out app source into a Databricks workspace folder.

`databricks apps deploy --source-code-path` requires a workspace path, but the
GitHub runner only has a local checkout. This script copies the checkout into
the workspace (excluding VCS/cache dirs) so the deploy step can reference it.

Uses only the Python standard library. Auth comes from the DATABRICKS_HOST and
DATABRICKS_TOKEN environment variables.
"""
import base64
import json
import os
import urllib.error
import urllib.request

HOST = os.environ["DATABRICKS_HOST"].rstrip("/")
TOKEN = os.environ["DATABRICKS_TOKEN"]
SRC = os.environ.get("GITHUB_WORKSPACE", ".")
USER = "sambit.behura@tigeranalytics.com"

# Workspace API paths omit the /Workspace prefix; the Apps API requires it.
API_BASE = f"/Users/{USER}/bakehouse-chatbot-ci"
DEPLOY_PATH = "/Workspace" + API_BASE
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache"}


def api(method, path, payload=None, tolerate=False):
    req = urllib.request.Request(
        HOST + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req) as resp:
            body = resp.read().decode() or "{}"
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        detail = e.read().decode()[:200]
        if tolerate:
            print(f"  (ignored: {detail})")
            return {}
        raise


api("POST", "/api/2.0/workspace/mkdirs", {"path": API_BASE}, tolerate=True)

count = 0
for dirpath, dirnames, filenames in os.walk(SRC):
    dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
    rel_dir = os.path.relpath(dirpath, SRC)
    for fn in filenames:
        local = os.path.join(dirpath, fn)
        rel = os.path.normpath(os.path.join(rel_dir, fn)) if rel_dir != "." else fn
        ws_path = API_BASE + "/" + rel.replace(os.sep, "/")
        parent = os.path.dirname(ws_path)
        if parent:
            api("POST", "/api/2.0/workspace/mkdirs", {"path": parent}, tolerate=True)
        with open(local, "rb") as f:
            content = base64.b64encode(f.read()).decode()
        api(
            "POST",
            "/api/2.0/workspace/import",
            {"path": ws_path, "content": content, "format": "AUTO", "overwrite": True},
        )
        count += 1

print(f"Uploaded {count} files to {API_BASE}")
print(f"Deploy from: {DEPLOY_PATH}")

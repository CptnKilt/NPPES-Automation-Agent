"""Durable Teams notices. Delivery failures never change an import outcome."""

import json
import logging
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from urllib.parse import urlsplit
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

LOG = logging.getLogger("nppes.monthly")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def payload(status, message, job_id):
    return {"type": "message", "attachments": [{
        "contentType": "application/vnd.microsoft.card.adaptive",
        "content": {
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "type": "AdaptiveCard", "version": "1.4",
            "body": [
                {"type": "TextBlock", "text": f"NPPES Automation - {status.upper()}",
                 "weight": "Bolder", "size": "Large", "wrap": True},
                {"type": "FactSet", "facts": [
                    {"title": "Status", "value": status},
                    {"title": "Server", "value": os.environ.get("COMPUTERNAME", "Unknown")},
                    {"title": "Timestamp (UTC)", "value": datetime.now(UTC).isoformat()},
                    {"title": "Job ID", "value": job_id}]},
                {"type": "TextBlock", "text": message, "wrap": True}]
        }}]}


def send(card):
    url = os.environ.get("NPPES_TEAMS_WEBHOOK", "").strip()
    parts = urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.fragment or parts.port not in (None, 443)
            or not parts.hostname.endswith(".environment.api.powerplatform.com")):
        raise ValueError("Teams workflow environment variable is missing or invalid")
    request = Request(url, data=json.dumps(card).encode("utf-8"),
                      headers={"Content-Type": "application/json"}, method="POST")
    with build_opener(NoRedirect()).open(request, timeout=30) as response:
        if not 200 <= response.status < 300:
            raise ValueError("Teams workflow did not accept the notification")


@contextmanager
def connect(work_dir):
    with closing(sqlite3.connect(work_dir / "notifications.sqlite3")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS notices (id TEXT PRIMARY KEY, card TEXT NOT NULL, sent INTEGER NOT NULL DEFAULT 0)")
        yield db


def notify(work_dir, event_id, status, message):
    """Queue only fixed operational summaries; never pass raw exceptions or records."""
    try:
        if status not in ("Success", "Failure", "Warning"):
            raise ValueError("Invalid notification status")
        with connect(work_dir) as db:
            db.execute("INSERT OR IGNORE INTO notices (id, card) VALUES (?, ?)",
                       (event_id, json.dumps(payload(status, message, event_id))))
        flush(work_dir)
        with connect(work_dir) as db:
            return bool(db.execute("SELECT sent FROM notices WHERE id = ?", (event_id,)).fetchone()[0])
    except Exception as error:
        LOG.error("Notification queue unavailable (%s); import outcome unchanged", type(error).__name__)
        return False


def flush(work_dir):
    try:
        with connect(work_dir) as db:
            for event_id, card in db.execute("SELECT id, card FROM notices WHERE sent = 0 ORDER BY rowid").fetchall():
                try:
                    send(json.loads(card))
                except Exception as error:
                    # URLs and response bodies can contain credentials; never log them.
                    summary = f"HTTP {error.code}" if isinstance(error, HTTPError) else type(error).__name__
                    LOG.warning("Teams delivery pending (%s); will retry on the next run", summary)
                    break
                db.execute("UPDATE notices SET sent = 1 WHERE id = ?", (event_id,))
                db.commit()
                LOG.info("Teams workflow accepted notification: %s", event_id)
    except Exception as error:
        LOG.error("Notification queue unavailable (%s)", type(error).__name__)

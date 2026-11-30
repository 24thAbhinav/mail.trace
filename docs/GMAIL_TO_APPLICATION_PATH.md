# Gmail to Application Processing Path

This document traces one Gmail message through `mail.trace`, from OAuth and
watch registration to Pub/Sub, Gmail History API synchronization, LLM
classification, and dashboard output.

The important design idea is:

> Gmail change detection and email ingestion happen first. LLM analysis happens
> afterward on the persisted raw email.

That separation keeps the Gmail/Pub/Sub request fast and makes processing
retryable.

## High-Level Flow

```text
User authorizes Gmail
        |
        v
Google OAuth callback stores refresh token in gmail_tokens
        |
        v
User clicks Register watch
        |
        v
Gmail users.watch(topicName=GMAIL_PUBSUB_TOPIC)
        |
        v
Gmail returns historyId + expiration
        |
        v
Application stores historyId in sync_state
        |
        v
New email arrives in Gmail
        |
        v
Gmail publishes {emailAddress, historyId} to Pub/Sub
        |
        v
Pub/Sub POSTs a wrapped, base64-encoded notification to /pubsub/push
        |
        v
Backend calls Gmail History API from the stored cursor
        |
        v
Backend fetches full messages through messages.get()
        |
        v
Raw emails are stored as PENDING
        |
        v
Background processor claims PENDING -> PROCESSING
        |
        v
LangGraph classifies and extracts structured application data
        |
        v
Postgres stores applications, events, and processing results
        |
        v
React dashboard displays the application
```

## 1. Gmail OAuth

The user starts from the Settings page. The frontend builds the backend OAuth
URL in `frontend/src/services/api.ts`:

```typescript
export async function getAuthUrl(): Promise<string> {
  const base = import.meta.env.VITE_API_URL ?? ''
  return `${base}/auth/google`
}
```

The backend route is `google_oauth_start` in `backend/app/main.py`:

```python
@app.get("/auth/google", tags=["auth"])
def google_oauth_start(...):
    state = generate_state()
    url, code_verifier = authorization_url(settings, state)
    response = RedirectResponse(url)
    response.set_cookie(STATE_COOKIE, state, ...)
    response.set_cookie(CODE_VERIFIER_COOKIE, code_verifier, ...)
    return response
```

The `state` cookie prevents CSRF. The code verifier is used for PKCE.

After Google authorizes the user, Google redirects to:

```text
https://job-tracker-tvs4.onrender.com/auth/google/callback
```

`google_oauth_callback` validates the state and calls:

```python
exchange_code(settings, code, code_verifier, session=session)
```

`exchange_code` in `backend/app/gmail/oauth.py` exchanges the authorization code
for Gmail credentials and stores the credential JSON in the `gmail_tokens`
table. The refresh token is persisted so the application can continue working
after Render restarts.

The successful callback redirects back to the configured frontend:

```python
frontend_url = os.getenv("FRONTEND_URL") or "http://localhost:5173"
response = RedirectResponse(frontend_url.rstrip("/"), status_code=303)
```

## 2. Registering the Gmail Watch

The Settings page calls:

```typescript
export async function registerWatch() {
  const { data } = await api.post('/gmail/watch')
  return data
}
```

That reaches `start_gmail_watch` in `backend/app/main.py`, which calls
`register_watch` in `backend/app/gmail/service.py`:

```python
watch_resp = (
    service.users()
    .watch(
        userId="me",
        body={"topicName": os.environ["GMAIL_PUBSUB_TOPIC"]},
    )
    .execute()
)
```

Conceptually, this tells Gmail:

> Watch this mailbox and publish a notification to this Pub/Sub topic whenever
> the mailbox changes.

The watch response looks conceptually like this:

```json
{
  "historyId": "123456789",
  "expiration": "1795862400000"
}
```

The returned `historyId` is not an email ID. It is a cursor representing a
position in Gmail's mailbox change history.

The backend then gets the Gmail address and seeds the cursor:

```python
profile = service.users().getProfile(userId="me").execute()
email_address = profile["emailAddress"]

ensure_cursor(session, email_address, str(watch_resp["historyId"]))
session.commit()
```

`ensure_cursor` only creates the cursor if one does not already exist. Renewing
the watch does not overwrite the existing cursor, which prevents missed
history during watch renewal.

## 3. What Gmail Sends When a New Email Arrives

Gmail does not send the full email body through Pub/Sub.

When a mailbox changes, Gmail publishes a lightweight notification similar to:

```json
{
  "emailAddress": "chauhanabhinav822@gmail.com",
  "historyId": "123456999"
}
```

Pub/Sub wraps that data in its push envelope and base64-encodes the inner
message:

```json
{
  "message": {
    "data": "base64-encoded-json"
  }
}
```

The Pub/Sub push subscription must target:

```text
https://job-tracker-tvs4.onrender.com/pubsub/push
```

## 3.1 The Three Different IDs

There are three different kinds of IDs in this flow. Confusing them is the
most common source of misunderstanding.

| ID | Created by | Meaning | Used by this application |
|---|---|---|---|
| `historyId` | Gmail | A cursor/position in the mailbox change log | Stored in `sync_state`; passed to `history.list(startHistoryId=...)` |
| Gmail `messageId` | Gmail | The immutable ID of one email message | Passed to `messages.get(id=...)`; stored as `emails.message_id` |
| Pub/Sub `messageId` | Pub/Sub | The ID of the transport delivery | Ignored by this application |

There is also a `threadId` on Gmail messages. It groups messages in the same
conversation, but it is not the ID used to fetch one message.

### `historyId` Is a Cursor, Not a Message

Suppose registering the watch returns:

```text
historyId = H100
```

The backend stores `H100` as the last mailbox position it has synchronized.
It does not ask Gmail for a message called `H100`.

Later, Gmail receives two emails:

```text
Mailbox history:

H100  <- cursor stored after Register watch
H101  <- new email A was added
H102  <- label change somewhere else
H105  <- new email B was added
```

Gmail then publishes a notification containing a newer mailbox position, for
example:

```json
{
  "emailAddress": "user@gmail.com",
  "historyId": "H105"
}
```

The backend does not fetch `H105` as a message. It asks Gmail:

```http
GET /gmail/v1/users/me/history?startHistoryId=H100
```

Gmail returns the changes after `H100`. The records may contain message IDs:

```json
{
  "history": [
    {
      "id": "H101",
      "messagesAdded": [
        {"message": {"id": "m-email-a", "threadId": "t-10"}}
      ]
    },
    {
      "id": "H105",
      "messagesAdded": [
        {"message": {"id": "m-email-b", "threadId": "t-22"}}
      ]
    }
  ],
  "historyId": "H105"
}
```

The application extracts the Gmail message IDs:

```python
message_ids = {"m-email-a", "m-email-b"}
```

Then it fetches each actual email separately:

```http
GET /gmail/v1/users/me/messages/m-email-a?format=full
GET /gmail/v1/users/me/messages/m-email-b?format=full
```

Those `messages.get` responses contain the subject, sender, MIME payload, body,
labels, thread ID, and other message data. Only after both messages have been
stored does the backend save `H105` as the new cursor.

The next notification starts from `H105`, not from the Pub/Sub message ID and
not from `m-email-b`:

```text
stored cursor: H105
next history.list call: startHistoryId=H105
```

### Why Gmail Uses This Two-Step Mechanism

Gmail intentionally keeps push notifications small. A notification says:

> Something changed in this mailbox after this history position.

The application then decides what changed by reading the History API and gets
the full email only for the message IDs it needs. This avoids putting full
email bodies into Pub/Sub messages and lets Gmail coalesce several changes into
one notification.

One notification can represent multiple new emails. Multiple notifications can
also refer to overlapping history ranges. That is why the backend:

1. Uses the stored cursor as the source of truth.
2. Collects message IDs in a set to deduplicate one sync response.
3. Checks `emails.message_id` before fetching/persisting.
4. Has a database uniqueness constraint as a final duplicate safeguard.

## 4. Pub/Sub Push Handler

The backend route is `pubsub_push` in `backend/app/main.py`:

```python
body = await request.json()
data = body["message"]["data"]
notification = json.loads(base64.b64decode(data).decode("utf-8"))
email_address = notification["emailAddress"]

sync_history(
    service,
    session,
    email_address,
    fallback_history_id=notification.get("historyId"),
)
```

The notification's `historyId` is only a fallback. The stored database cursor
is authoritative because notifications can be delayed, duplicated, or arrive
out of order.

After synchronization succeeds, the endpoint schedules processing and returns
success to Pub/Sub:

```python
background_tasks.add_task(_drain_pending_emails)
return {"status": "ok"}
```

The response is intentionally fast. Gmail/Pub/Sub does not wait for the LLM.

## 5. Incremental History Sync

The main implementation is `sync_history` in
`backend/app/gmail/sync.py`.

First, it reads and locks the stored cursor:

```python
start_id = _lock_cursor(session, email_address) or fallback_history_id
```

Then it asks Gmail for mailbox changes after that cursor:

```python
response = (
    service.users()
    .history()
    .list(userId="me", startHistoryId=start_id)
    .execute()
)
```

Gmail returns history records containing message changes. The backend collects
message IDs from `messagesAdded`:

```python
for record in response.get("history", []):
    for added in record.get("messagesAdded", []):
        message_id = (added.get("message") or {}).get("id")
        if message_id:
            message_ids.add(message_id)
```

The notification still does not contain the message body. For every new message
ID, the backend requests the complete Gmail message:

```python
message = (
    service.users()
    .messages()
    .get(userId="me", id=message_id, format="full")
    .execute()
)
```

The message is converted into database fields and stored as `PENDING`:

```python
fields = extract_email_fields(message)
session.add(
    Email(
        message_id=fields.message_id,
        thread_id=fields.thread_id,
        sender_email=fields.sender_email,
        recipient_email=fields.recipient_email,
        subject=fields.subject,
        date=fields.date,
        body=fields.body,
    )
)
```

Only after all messages are fetched and persisted does the backend advance the
cursor and commit:

```python
set_cursor(session, email_address, str(latest_history_id))
session.commit()
```

This ordering matters. If fetching or storing a message fails, the cursor does
not advance, so the change can be retried later.

## 6. Background Processing

`pubsub_push` schedules `_drain_pending_emails`:

```python
def _drain_pending_emails(limit: int = PROCESS_BATCH_LIMIT) -> None:
    with Session(database.engine) as session:
        process_pending_emails(session, limit=limit)
```

The current batch limit is 25.

`process_pending_emails` calls `claim_pending_emails`:

```python
emails = claim_pending_emails(
    session,
    limit=limit,
    include_failed=retry_failed,
)
```

The claim function uses database locking:

```python
statement = (
    select(Email)
    .where(Email.status == EmailStatus.PENDING)
    .order_by(col(Email.id))
    .limit(limit)
    .with_for_update(skip_locked=True)
)
```

Claimed rows immediately change state:

```python
for email in emails:
    email.status = EmailStatus.PROCESSING
    email.updated_at = utcnow()
session.commit()
```

`FOR UPDATE SKIP LOCKED` means two concurrent workers should claim different
emails instead of processing the same email twice.

## 7. LangGraph Classification and Extraction

Each claimed email becomes an `ApplicationState`:

```python
{
    "email_subject": email.subject or "",
    "email_body": email.body or "",
    "source_email_id": email.message_id,
    "sender_email": email.sender_email,
    "received_at": email.received_at,
}
```

The graph is defined in `backend/app/graph/graph.py`:

```python
graph.add_node("classify_email", classify_email)
graph.add_node("extract", extract)

graph.add_edge(START, "classify_email")
graph.add_conditional_edges(
    "classify_email",
    should_process,
    {
        "process": "extract",
        "ignore": END,
    },
)
graph.add_edge("extract", END)
```

The first LLM call asks whether this is related to a job application:

```python
result = classifier_llm.invoke(
    f"""Analyze whether this email is related to a job application...

Subject: {state.get("email_subject", "")}

Body:
{state.get("email_body", "")}
"""
)
```

The classifier returns structured data:

```python
class Classifier(BaseModel):
    is_application_email: bool
```

If the classifier says `false`, the workflow ends and the email is recorded as
skipped.

If it says `true`, the extraction node runs with structured output:

```python
class ApplicationExtraction(BaseModel):
    company: str
    role: str
    status: ApplicationStatus
    summary: str | None
    action_url: str | None
    event_date: str | None
```

The current OpenCode Go model is configured as:

```python
llm = ChatOpenAI(
    model="mimo-v2.6-flash",
    base_url="https://opencode.ai/zen/go/v1",
)
```

## 8. Database Results

For a relevant email, processing writes:

```text
emails
    Raw Gmail message and processing status

applications
    Current/latest application snapshot for the company and role

application_events
    Timeline event generated from this email

processed_emails
    Audit record showing processed or skipped result
```

The application processor updates the raw email only after the database writes
succeed:

```python
email.status = EmailStatus.COMPLETED
email.error = None
email.updated_at = utcnow()
session.add(email)
session.commit()
```

If the LLM or database operation fails:

```python
session.rollback()
return _record_processing_failure(session, email, str(exc))
```

The email becomes `FAILED` and can be retried with:

```text
POST /emails/process?retry_failed=true
```

## 9. Full Sync Path

Full Sync is a manual backfill path. The frontend calls:

```typescript
export async function triggerFullSync(): Promise<SyncResult> {
  const { data } = await api.post<SyncResult>('/gmail/sync')
  return data
}
```

The backend calls `full_sync` instead of `sync_history`:

```python
listed = full_sync(
    service,
    session,
    email_address,
    max_messages=max_messages,
)
```

The endpoint caps the request at 500 messages, with the frontend defaulting to
100. `full_sync` lists messages newest-first and uses the message ID uniqueness
constraint to avoid duplicate rows.

Full Sync is useful for:

- Initial backfill after connecting Gmail
- Recovering after an expired history cursor
- Re-running the pending-email drain

Full Sync does not mean the LLM runs synchronously inside the HTTP request. The
Gmail fetch completes first, then `_drain_pending_emails` is scheduled as a
background task.

## 10. Watch Renewal

Gmail watches expire after approximately seven days. The backend renews them:

```python
WATCH_RENEW_INTERVAL_SECONDS = 6 * 24 * 60 * 60
```

On startup:

```python
await asyncio.to_thread(renew_watch_if_configured)
```

While running:

```python
async def _renew_watch_periodically() -> None:
    while True:
        await asyncio.sleep(WATCH_RENEW_INTERVAL_SECONDS)
        await asyncio.to_thread(renew_watch_if_configured)
```

Renewal calls `users.watch` again, but `ensure_cursor` preserves the existing
history cursor.

## 11. Dashboard Activity Status

The dashboard polls:

```text
GET /processing/status
```

Example response:

```json
{
  "processing": true,
  "processing_count": 1,
  "pending_count": 2,
  "current": {
    "subject": "Application update from XYZ",
    "sender_email": "jobs@xyz.com"
  }
}
```

This powers the activity strip at the top of the Applications page. It is only
an operational status display; it does not control the processing worker.

## Interview Summary

> I use Gmail's watch API to subscribe a mailbox to a Google Pub/Sub topic. A
> Gmail change produces a small notification containing an email address and a
> history cursor, not the message body. The FastAPI Pub/Sub handler decodes that
> notification and uses Gmail's History API from the last cursor to find new
> message IDs. It fetches each full message, stores it as `PENDING`, and commits
> the cursor only after persistence succeeds. A background worker claims pending
> rows with PostgreSQL row locks, sends each email through a LangGraph classifier
> and structured extractor, and writes application snapshots, timeline events,
> and processing audit records. Unique message IDs and cursor-based sync make
> duplicate Pub/Sub deliveries safe.

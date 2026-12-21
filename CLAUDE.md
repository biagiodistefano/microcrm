# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

MicroCRM is a Django-based lead management system for event promotion. The system includes:
- REST API for lead management (Django Ninja)
- Admin interface with custom dashboard (Django Unfold)
- Celery-based background tasks for AI research using Google Gemini Deep Research
- Google SSO authentication
- Historical tracking of all lead changes (django-simple-history)

## Tech Stack

- **Framework**: Django 5.2+ (Python 3.14+)
- **Package Manager**: uv
- **API**: django-ninja + ninja-extra
- **Admin**: django-unfold
- **Task Queue**: Celery + Redis + django-celery-beat
- **Database**: SQLite (dev), PostgreSQL (prod)
- **AI**: Google Gemini Deep Research API

## Development Commands

### Initial Setup
```bash
make setup  # Creates .env, installs deps, runs migrations, bootstraps data
```

### Daily Development
```bash
make run              # Start Django dev server
make run-celery       # Start Celery worker
make run-celery-beat  # Start Celery beat scheduler
make shell            # Django shell
```

### Code Quality
```bash
make format  # Auto-format with ruff
make lint    # Lint and fix with ruff
make mypy    # Type check with mypy --strict
make check   # Run all: format, lint, mypy
```

### Testing
```bash
make test         # Run all tests with coverage
make test-failed  # Re-run only failed tests
```

### Database
```bash
make migrations  # Create migrations
make migrate     # Apply migrations
make bootstrap   # Load initial data (LeadTypes, etc.)
make nuke-db     # ⚠️ Nuclear option: delete db + migrations, start fresh
```

### Testing Individual Tests
```bash
# Run specific test file
uv run pytest src/leads/tests/test_service.py -v

# Run specific test function
uv run pytest src/leads/tests/test_service.py::test_create_lead -v

# Run with coverage for specific module
uv run pytest --cov=leads.service src/leads/tests/test_service.py -v
```

## CLI Client (cli.py)

A Typer-based CLI client for the MicroCRM API. Configure via environment variables:
- `CRM_BASE_URL` - API base URL (default: `http://localhost:8000/api`)
- `API_KEY` - API authentication key

### Main Commands
```
python cli.py [OPTIONS] COMMAND [ARGS]...

Commands:
  config      Show current CLI configuration
  leads       Manage leads
  cities      Manage cities
  types       Browse lead types
  tags        Browse tags
  actions     Manage actions/tasks
  jobs        Manage research jobs
  templates   Manage email templates
  emails      View sent emails
  drafts      Manage email drafts
  messages    Manage outreach (DM) messages
```

### leads
```
leads list      [--page] [--page-size] [--search] [--status] [--temperature]
                [--type] [--city-id] [--city] [--country] [--tag] [--no-draft] [--raw]
leads get       LEAD_ID [--raw]
leads create    --name [--email] [--phone] [--company] [--type] [--city]
                [--country] [--iso2] [--telegram] [--instagram] [--website]
                [--source] [--status] [--temperature] [--tag] [--notes]
                [--value] [--raw]
leads update    LEAD_ID [--name] [--email] [--phone] [--company] [--type]
                [--city] [--country] [--iso2] [--telegram] [--instagram]
                [--website] [--source] [--status] [--temperature] [--tag]
                [--notes] [--value] [--raw]
leads delete    LEAD_ID [--force]
leads merge     PRIMARY OTHER... [--force] [--raw]   (merge duplicates into PRIMARY; preview unless --force)
leads import    FILE [--dry-run]
leads emails    LEAD_ID [--raw]
```

### messages (Outreach / DM messages; sending is always manual)
```
messages list      [--page] [--page-size] [--status] [--channel] [--batch] [--assigned-to]
                   [--lead] [--created-since] [--search] [--raw]
messages get       MESSAGE_ID [--raw]
messages create    --lead --channel --text --assigned-to [--humanized-hash] [--batch] [--raw]
messages mark-sent MESSAGE_ID [--raw]
messages skip      MESSAGE_ID [--raw]
```
New lead fields (`--bluesky --facebook --linkedin --whatsapp --ticketing-platform --external-ref`) are on
`leads create/update`; `leads import FILE --upsert` dedupes via `POST /leads/upsert`. `drafts create` takes
`--assigned-to --from-email --humanized-hash --batch`. Leads with `do_not_contact` refuse new messages/drafts.

### cities
```
cities list     [--page] [--page-size] [--search] [--country] [--raw]
cities get      CITY_ID [--raw]
cities create   --name --country [--iso2] [--raw]
cities research CITY_ID [--raw]
```

### types
```
types list      [--raw]
```

### tags
```
tags list       [--search] [--raw]
```

### actions
```
actions list    [--page] [--page-size] [--search] [--lead] [--status]
                [--due-date] [--due-before] [--due-after] [--raw]
actions get     ACTION_ID [--raw]
actions create  --lead --name [--notes] [--due-date] [--raw]
actions update  ACTION_ID [--name] [--notes] [--status] [--due-date] [--raw]
actions delete  ACTION_ID [--force]
```

### jobs (Research Jobs)
```
jobs list       [--page] [--page-size] [--search] [--city-id] [--status]
                [--country] [--raw]
jobs get        JOB_ID [--raw]
jobs create     --city [--raw]
jobs run        JOB_ID [--raw]
jobs reprocess  JOB_ID [--raw]
jobs delete     JOB_ID [--force]
```

### templates (Email Templates)
```
templates list   [--search] [--raw]
templates get    TEMPLATE_ID [--raw]
templates create --name --subject --body [--language] [--raw]
templates update TEMPLATE_ID [--name] [--subject] [--body] [--language] [--raw]
templates delete TEMPLATE_ID [--force]
```

### emails (Sent Emails)
```
emails list     [--page] [--page-size] [--lead] [--template] [--status] [--raw]
emails get      EMAIL_ID [--raw]
```

### drafts (Email Drafts)
```
drafts list     [--page] [--page-size] [--lead] [--template] [--raw]
drafts get      DRAFT_ID [--raw]
drafts create   --lead --subject --body [--template] [--to] [--bcc] [--raw]
drafts update   DRAFT_ID [--subject] [--body] [--template] [--to] [--bcc] [--raw]
drafts delete   DRAFT_ID [--force]
drafts send     DRAFT_ID... [--force] [--raw]   (needs CRM_TOKEN; max 10; only your assigned drafts)
```

### Common Options
- `-r, --raw` - Output raw JSON instead of formatted tables
- `-p, --page` - Page number for paginated results
- `-s, --page-size` - Items per page
- `-q, --search` - Search/filter text
- `-f, --force` - Skip confirmation prompts

### Examples
```bash
# List leads in Berlin with hot temperature
python cli.py leads list --city Berlin --temperature hot

# Create a new lead
python cli.py leads create --name "Test Venue" --city Berlin --country Germany --type Venue

# Import leads from JSON file
python cli.py leads import leads.json

# Start research for a city
python cli.py cities research 11

# Check research job status
python cli.py jobs list --status completed
```

## API Notes

- `PUT` on leads/messages/drafts is a full replacement: omitted fields reset to their defaults (including the
  new `bluesky`, `facebook`, `linkedin`, `whatsapp`, `external_ref`, `ticketing_platforms`). Use `PATCH` or
  `POST /leads/upsert` to change only some fields. `PUT` never touches `do_not_contact`.
- `POST /leads/upsert` returns `{id, created, do_not_contact, matched_on}`. `external_ref` is lowercased and
  stripped everywhere. Aggregator/social websites (linktr.ee, instagram.com, ...) are never a dedupe key.
- `POST /leads/merge` `{primary_id, other_ids}` merges duplicate leads (service `merge_leads`, also the admin
  "Merge selected leads…" action): fills blank primary fields, appends notes, unions tags, moves contacts/actions/
  DMs/drafts/emails, deletes the others; any do-not-contact lead makes the result do-not-contact. Max 20 leads.
- Marking a lead do-not-contact skips its draft DMs, deletes its unsent email drafts (history is kept), and blocks
  every send path. An assigned email draft can only be sent by its assignee or a superuser, from their own Gmail.

- **Personal API tokens** (`UserApiToken`; admin: "API Tokens", staff create/revoke their own, plaintext shown once,
  only the sha256 is stored): send `Authorization: Bearer <token>` to authenticate as that user (`request.auth` is the
  `User`; use `leads.auth.get_request_user` / `require_request_user`). `X-API-Key` keeps working for everything else.
  The CLI reads the token from `CRM_TOKEN`. Tokens only work for staff users and only on: draft send endpoints,
  `GET` leads/email-drafts/messages, `POST /messages/{id}/mark-sent`, `GET /messages/{id}/contact-check`; anything
  else falls through to the `X-API-Key` (the CLI sends both headers), so a token alone gets 401 there. There is no `leads/{id}/send-email` endpoint any more: the
  only API send path is the token draft-send flow.
- **Follow-up lifecycle** (`_record_touch`): every sent DM (mark-sent) and email (admin, draft or token API send) sets
  last_contact, moves new/qualified to contacted and completes the lead's open follow-up actions: auto-created ones
  whatever their due date, hand-written "follow up ..." ones only once due. Then it schedules the next one: a `contacted`
  lead gets +4 days after the 1st touch, +7 after the 2nd and none from the 3rd (touches = sent DMs + sent emails); a
  lead at any later status always gets +4, a do-not-contact lead none.
- **Sending drafts needs a personal token** (shared `X-API-Key` alone gets 403): `POST /email-drafts/{id}/send` and
  `POST /email-drafts/send` `{draft_ids}` (max 10) send only drafts assigned to the token's user, from their Gmail, via
  `service.send_draft_as_user`. Per-draft refusals (reported as `reasons`, nothing sent): not assigned, do-not-contact,
  already contacted (`service.already_contacted_reasons`: non-failed EmailSent, sent DM, lead status beyond
  new/qualified, last_contact set), not humanized, no active Gmail, placeholders, daily limit
  (`EMAIL_SEND_DAILY_LIMIT_PER_USER`, default 50). Success: lead new/qualified -> contacted, last_contact today,
  follow-ups updated (see Follow-up lifecycle), draft deleted. `GET /messages/{id}/contact-check` uses the same rules;
  `POST /messages/{id}/mark-sent` with a token records `sent_by`.
- **Signature**: `send_email_to_lead` (so admin sends, draft sends and the token API alike) appends the sending
  user's `EmailSignature` after `<p><br></p><p>--</p>`; idempotent (skipped when the body already contains the
  signature text, e.g. the admin editor pre-filled it). The block is wrapped in `<div data-revel-signature>`. The admin editor no longer pre-fills the
  signature (a note says it is added when sending).
- **A FAILED send may still have been delivered** (Gmail can accept a message and the response be lost, or a later
  step fail). Check Gmail's Sent folder before retrying a failed or unknown send.
- **Send phases**: reserve (locks the user's GmailConnection + lead, commits a PENDING EmailSent) -> Gmail call outside
  any transaction -> commit SENT + lead updates, or FAILED. The draft-send views are exempted from ATOMIC_REQUESTS by
  `crm.middleware.NonAtomicSendMiddleware`. A PENDING row blocks resends; older than 15 min the admin shows
  "send outcome unknown, check Gmail Sent"; superusers resolve PENDING rows via the Sent Emails actions "Mark sent
  (confirmed in Gmail)" / "Mark failed". Admin sends refuse while the lead has a PENDING row.

## Architecture

### Project Layout
```
src/
├── conftest.py             # Global test configuration (DB, Celery, auth)
├── crm/                    # Django project root
│   ├── settings.py         # Main settings (uses python-decouple)
│   ├── urls.py             # Root URL config
│   ├── api.py              # API initialization + health check
│   ├── dashboard.py        # Custom admin dashboard
│   └── celery.py           # Celery app config
└── leads/                  # Main app
    ├── models.py           # DB models
    ├── schema.py           # API schemas (Pydantic)
    ├── controllers.py      # API endpoints (Ninja controllers)
    ├── service.py          # Business logic layer
    ├── tasks.py            # Celery background tasks
    ├── admin.py            # Admin interface config
    └── tests/              # Test suite
```

### Data Model

**Core Models:**
- `Lead`: Main CRM entity with status, temperature, contact info, social links
- `City`: Lead location (name + country + ISO2 code)
- `LeadType`: Categorization (e.g., "Collective", "Venue", "Promoter")
- `Tag`: Many-to-many for flexible categorization
- `ResearchJob`: Tracks Gemini Deep Research jobs (status, results, leads created)
- `ResearchPromptConfig`: Singleton config for AI research prompt template

**Important Patterns:**
- Historical tracking enabled on `Lead` model via `simple_history`
- All related objects (City, LeadType, Tags) are auto-created via case-insensitive lookup in `service.py`
- Research jobs have a unique constraint preventing duplicate active research per city

### API Architecture (src/crm/api.py + src/leads/controllers.py)

The API uses **django-ninja-extra** with a controller-based pattern:

1. **API Registration** (src/crm/api.py):
   - `NinjaExtraAPI` instance with API key auth (disabled in DEBUG mode)
   - Controllers registered via `api.register_controllers()`
   - Auth uses `X-API-Key` header

2. **Controller Pattern** (src/leads/controllers.py):
   - Controllers decorated with `@api_controller("/path", tags=["Tag"])`
   - Routes defined with `@route.get/post/put/patch/delete`
   - Built-in pagination via `@paginate(PageNumberPaginationExtra)`
   - Built-in search via `@searching(Searching, search_fields=[...])`
   - Filtering via FilterSchema classes (e.g., `LeadFilterSchema`)

3. **Business Logic Separation**:
   - Controllers handle HTTP concerns (validation, pagination, responses)
   - All business logic lives in `service.py` functions
   - Service layer handles related object creation/lookup

### Background Tasks (src/leads/tasks.py)

**Gemini Deep Research Integration:**
1. `start_research(city_id)`: Initiates research job
   - Creates `ResearchJob` with PENDING status
   - Builds prompt from `ResearchPromptConfig` singleton
   - Calls Gemini Deep Research API with structured output (Pydantic schema)
   - Updates job to RUNNING with interaction ID

2. `poll_research_jobs()`: Periodic task (runs via celery-beat)
   - Polls all RUNNING jobs (filters by status)
   - Calls `process_research_job()` synchronously for each job
   - Returns summary of processed/completed/failed jobs

3. `process_research_job(job_id)`: Process a single research job
   - Fetches interaction from Gemini API
   - Handles completed/failed/cancelled/running states
   - Can be called synchronously from `poll_research_jobs()`
   - Can be triggered manually from admin panel via action
   - Creates/updates leads from structured results
   - Lead deduplication via email, phone, instagram, telegram, website, or name+city

**Lead Creation Strategy:**
- Existing leads: fills blank fields only (non-destructive merge)
- New leads: created with source="Gemini Deep Research"
- Tags are always additive

**Response Parsing (3-tier fallback):**
1. Direct JSON parsing (ideal case)
2. JSON extraction heuristic (handles malformed responses with schema mixed in)
3. AI-powered fallback using gemini-2.0-flash-exp to parse raw text

### Admin Interface (src/crm/dashboard.py + src/leads/admin.py)

- Uses django-unfold for modern UI
- Custom sidebar navigation defined in settings.py `UNFOLD` config
- Dashboard callback in `crm.dashboard.dashboard_callback`
- Historical changes viewable via simple_history integration

## Configuration (.env)

Key environment variables:
- `SECRET_KEY`: Django secret (required in prod)
- `DEBUG`: Boolean (default True)
- `ALLOWED_HOSTS`: CSV list (default localhost,127.0.0.1)
- `CSRF_TRUSTED_ORIGINS`: CSV list of trusted origins for CSRF validation (REQUIRED in prod, e.g., "https://crm.example.com")
- `ADMIN_URL`: Custom admin path (default "admin/")
- `API_KEY`: API authentication key (default "dev-api-key")
- `GEMINI_API_KEY`: Required for research tasks
- `REDIS_HOST`, `REDIS_PORT`: Celery broker
- `GOOGLE_SSO_CLIENT_ID`, `GOOGLE_SSO_CLIENT_SECRET`: OAuth
- `GOOGLE_SSO_SUPERUSER_LIST`: CSV of emails to auto-promote

PostgreSQL (prod only):
- `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`

## Code Quality Standards

### Linting (Ruff)
- Line length: 120 chars
- Migrations excluded from docstring rules
- Google-style docstrings required
- Max complexity: 10
- Import sorting enabled

### Type Checking (Mypy)
- Strict mode with `--extra-checks --warn-unreachable --warn-unused-ignores`
- Django stubs configured (`django-stubs[compatible-mypy]`)
- Migrations excluded from checks
- See `pyproject.toml` for third-party ignore overrides

### Typing Style
- Always use `import typing as t` instead of `from typing import ...`
- Reference types as `t.Any`, `t.Annotated`, etc.

### Testing (Pytest)
- All tests in `src/leads/tests/`
- Uses `pytest-django` with `DJANGO_SETTINGS_MODULE=crm.settings`
- Test configuration (in-memory DB, Celery eager mode) handled via `src/conftest.py` fixtures
- Coverage configured to omit migrations, management commands, wsgi/asgi
- Fixtures in `conftest.py` files

## Docker

Multi-stage Dockerfile:
1. **Builder**: Uses uv to install deps, collects static files
2. **Runtime**: Minimal Python 3.14 slim image, runs as non-root `appuser`

Entrypoint script runs migrations only when starting gunicorn (web process).

## Common Patterns

### Adding a New API Endpoint
1. Define input/output schemas in `schema.py`
2. Add business logic function to `service.py`
3. Add route to appropriate controller in `controllers.py`
4. Write tests in `tests/`

### Adding a Celery Task
1. Define task in `tasks.py` with `@shared_task`
2. For periodic tasks, create via admin or migration (see `0006_add_poll_research_periodic_task.py`)
3. Configure schedule in django-celery-beat admin

### Working with Related Objects
Always use the service layer functions for related object creation:
- `get_or_create_city(city_in)` - case-insensitive by name+country
- `get_or_create_lead_type(name)` - case-insensitive by name
- `get_or_create_tags(tag_names)` - case-insensitive by name

These ensure consistent lookup behavior across API and tasks.

## Skills

Project-local skills are available in `.claude/skills/` for specialized workflows.

### Researching Lead (`/researching-lead`)

Research a specific lead to gather context before outreach.

```
/researching-lead 123
/researching-lead --city Vienna --status new
```

**Workflow:**
1. Get lead data via CLI
2. Check email history
3. Web search (website, Instagram if available)
4. Identify pain points and Revel fit
5. Update lead notes with research findings

See `.claude/skills/researching-lead/SKILL.md` for full documentation.

### Drafting Email (`/drafting-email`)

Write personalized warm outreach emails and create drafts.

```
/drafting-email 123
/drafting-email --city Berlin --status new
```

**Workflow:**
1. Get lead data via CLI
2. Check email history (avoid repetition)
3. Determine language (IT for Italy, EN otherwise)
4. Select template type based on lead_type
5. Write personalized email following tone guidelines
6. Validate against quality checklist
7. Create draft via CLI (no sending)

See `.claude/skills/drafting-email/SKILL.md` for full documentation.

### Email Templates

9 templates available (3 types x 3 languages):

| Lead Type | EN | DE | IT |
|-----------|----|----|-----|
| Individual/Facilitator | #2 | #15 | #11 |
| Organization/Collective | #3 | #16 | #12 |
| Venue | #4 | #17 | #13 |

**Language Selection:**
- Italy: Italian (IT)
- All others (including DACH): English (EN)

Note: Prefer English for Germany/Austria/Switzerland to enable warm follow-up conversations.

### Combined Workflow

For comprehensive outreach:

```
# 1. Research leads in a city
/researching-lead --city Vienna --status new

# 2. Draft emails for researched leads
/drafting-email --city Vienna --status new

# 3. Review drafts
python cli.py drafts list

# 4. Send approved drafts
python cli.py drafts send {DRAFT_ID}
```
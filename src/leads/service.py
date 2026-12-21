"""Business logic for leads."""

import dataclasses
import logging
import re
import typing as t
from datetime import date, timedelta
from urllib.parse import urlparse

from django.conf import settings
from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser, User
from django.core.mail import EmailMessage
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from ninja.errors import HttpError

from leads.models import (
    Action,
    City,
    Contact,
    EmailDraft,
    EmailSent,
    EmailSignature,
    EmailTemplate,
    GmailConnection,
    Lead,
    LeadType,
    OutreachMessage,
    ResearchJob,
    Tag,
)
from leads.schema import (
    ActionIn,
    ActionPatch,
    CityIn,
    ContactIn,
    ContactPatch,
    EmailDraftIn,
    EmailDraftPatch,
    EmailTemplateIn,
    EmailTemplatePatch,
    LeadIn,
    LeadPatch,
    LeadUpsertIn,
    OutreachMessageIn,
    OutreachMessagePatch,
    ResearchJobIn,
)

CONTACT_FIELDS: tuple[str, ...] = ("email", "phone", "telegram", "instagram", "website")
# Lead-only identity fields (not mirrored on Contact) that also count as dedupe keys
LEAD_ONLY_MATCH_FIELDS: tuple[str, ...] = ("bluesky", "facebook", "linkedin", "whatsapp")
LEAD_MATCH_FIELDS: tuple[str, ...] = (*CONTACT_FIELDS, *LEAD_ONLY_MATCH_FIELDS)
MERGED_IDENTITY_FIELDS: tuple[str, ...] = LEAD_ONLY_MATCH_FIELDS
# Fields filled on an existing lead only when currently blank
LEAD_FILL_FIELDS: tuple[str, ...] = ("company", "notes", "source", "external_ref", *LEAD_MATCH_FIELDS)
FOLLOW_UP_DAYS = 4
SECOND_FOLLOW_UP_DAYS = 7
# Days until the next follow-up of a still-`contacted` lead, indexed by touches sent minus one; none after the last
CONTACTED_FOLLOW_UP_DAYS: tuple[int, ...] = (FOLLOW_UP_DAYS, SECOND_FOLLOW_UP_DAYS)
EMAIL_FOLLOW_UP_NAME = "Follow up email"
DM_FOLLOW_UP_NAME = "Follow up {channel} DM"
AUTO_FOLLOW_UP_NOTES_PREFIX = "Follow up on "
AUTO_FOLLOW_UP_NAMES: frozenset[str] = frozenset(
    {EMAIL_FOLLOW_UP_NAME, *(DM_FOLLOW_UP_NAME.format(channel=c.label) for c in OutreachMessage.Channel)}
)
HAND_FOLLOW_UP_PREFIXES: tuple[str, ...] = ("follow up", "follow-up")
SIGNATURE_SEPARATOR = "<p><br></p><p>--</p>"
SIGNATURE_MARKER = "data-revel-signature"
MAX_SEND_BATCH = 10
STALE_PENDING_MINUTES = 15
DUPLICATE_SEND_MINUTES = 10  # an identical email to the same recipients within this window is a double click

logger = logging.getLogger(__name__)


def get_or_create_city(city_in: CityIn) -> City:
    """Get or create a city."""
    city, _ = City.objects.get_or_create(
        name__iexact=city_in.name,
        country__iexact=city_in.country,
        defaults={"name": city_in.name, "country": city_in.country, "iso2": city_in.iso2.upper()},
    )
    return city


def get_or_create_lead_type(name: str) -> LeadType:
    """Get or create a lead type."""
    lead_type, _ = LeadType.objects.get_or_create(name__iexact=name, defaults={"name": name})
    return lead_type


def get_or_create_tags(tag_names: list[str]) -> list[Tag]:
    """Get or create tags (case insensitive)."""
    tags = []
    for name in tag_names:
        tag, _ = Tag.objects.get_or_create(name__iexact=name, defaults={"name": name})
        tags.append(tag)
    return tags


def get_or_create_primary_contact(lead: Lead) -> Contact:
    """Return the primary Contact for a lead, creating a default one if missing."""
    primary = lead.contacts.filter(is_primary=True).first()
    if primary:
        return primary
    return Contact.objects.create(lead=lead, name="Primary", is_primary=True)


def _apply_lead_relations(lead: Lead, data: LeadIn | LeadPatch, is_patch: bool) -> None:
    """Set city / lead_type FKs from input data."""
    if data.city is not None:
        lead.city = get_or_create_city(data.city)
    elif not is_patch:
        lead.city = None

    if data.lead_type is not None:
        lead.lead_type = get_or_create_lead_type(data.lead_type)
    elif not is_patch:
        lead.lead_type = None


def _dual_write_primary_contact(lead: Lead, contact_updates: dict[str, str], is_patch: bool) -> None:
    """Mirror contact-field writes onto the lead's primary contact.

    Phase 4 will remove the Lead-level columns; until then writes land in both places.
    PUT semantics reset any non-mentioned contact fields on the primary.
    """
    if not contact_updates and is_patch:
        return
    primary = get_or_create_primary_contact(lead)
    for field, value in contact_updates.items():
        setattr(primary, field, value)
    if not is_patch:
        for field in CONTACT_FIELDS:
            if field not in contact_updates:
                setattr(primary, field, "")
    primary.save()


def sync_do_not_contact_timestamp(lead: Lead) -> None:
    """Stamp do_not_contact_at when suppression is switched on; reset the reason/stamp when switched off."""
    if lead.do_not_contact and lead.do_not_contact_at is None:
        lead.do_not_contact_at = timezone.now()
    elif not lead.do_not_contact:
        lead.do_not_contact_at = None
        lead.do_not_contact_reason = ""


def refuse_if_do_not_contact(lead: Lead) -> None:
    """Raise a 400 if the lead is suppressed (no outreach may be created for it).

    Raises:
        HttpError: 400 when the lead is marked do not contact.
    """
    if lead.do_not_contact:
        raise HttpError(400, f"Lead '{lead.name}' is marked do not contact; no outreach can be created for it")


def suppress_outreach(lead: Lead) -> None:
    """Neutralise pending outreach for a do-not-contact lead.

    Draft DMs are marked skipped; unsent email drafts are deleted (their history rows are kept by
    simple_history, so the audit trail survives, and nothing unsendable lingers in anyone's queue).
    """
    if not lead.do_not_contact:
        return
    for message in lead.messages.filter(status=OutreachMessage.Status.DRAFT):
        message.status = OutreachMessage.Status.SKIPPED
        message.save(update_fields=["status", "updated_at"])
    for draft in lead.email_drafts.all():
        draft.delete()


def mark_do_not_contact(lead: Lead, reason: str = "") -> Lead:
    """Suppress a lead (idempotent; keeps an existing reason when none is given)."""
    lead.do_not_contact = True
    if reason:
        lead.do_not_contact_reason = reason
    sync_do_not_contact_timestamp(lead)
    lead.save(update_fields=["do_not_contact", "do_not_contact_reason", "do_not_contact_at", "updated_at"])
    suppress_outreach(lead)
    return lead


def _ensure_external_ref_free(lead: Lead, external_ref: str) -> None:
    """Raise 409 if another lead already owns this (non-empty) external_ref."""
    if external_ref and Lead.objects.filter(external_ref=external_ref).exclude(pk=lead.pk).exists():
        raise HttpError(409, f"A lead with external_ref '{external_ref}' already exists")


def apply_lead_data(lead: Lead, data: LeadIn | LeadPatch, is_patch: bool = False) -> Lead:
    """Apply data to a lead, handling related objects and dual-writing contact fields."""
    exclude = {"city", "lead_type", "tags"}
    data_dict = data.model_dump(exclude=exclude, exclude_unset=is_patch)

    _ensure_external_ref_free(lead, data_dict.get("external_ref") or "")

    contact_updates: dict[str, str] = {}
    for field, value in data_dict.items():
        if value is None and field in ("ticketing_platforms", "do_not_contact", "do_not_contact_reason"):
            continue
        setattr(lead, field, value)
        if field in CONTACT_FIELDS:
            contact_updates[field] = value or ""

    _apply_lead_relations(lead, data, is_patch)
    sync_do_not_contact_timestamp(lead)
    lead.save()
    suppress_outreach(lead)

    _dual_write_primary_contact(lead, contact_updates, is_patch)

    if data.tags is not None:
        tags = get_or_create_tags(data.tags)
        lead.tags.set(tags)
    elif not is_patch:
        lead.tags.clear()

    return lead


def create_lead(data: LeadIn) -> Lead:
    """Create a new lead."""
    lead = Lead()
    return apply_lead_data(lead, data)


def update_lead(lead: Lead, data: LeadIn) -> Lead:
    """Update a lead (full replacement)."""
    return apply_lead_data(lead, data)


def patch_lead(lead: Lead, data: LeadPatch) -> Lead:
    """Partially update a lead."""
    return apply_lead_data(lead, data, is_patch=True)


def bulk_update_lead_tags(lead_ids: list[int], add: list[str], remove: list[str]) -> int:
    """Add and/or remove tags (case-insensitive names) on many leads. Returns how many leads exist and were touched."""
    leads = list(Lead.objects.filter(id__in=lead_ids))
    to_add = get_or_create_tags(add)
    to_remove = [tag for name in remove for tag in Tag.objects.filter(name__iexact=name)]
    with transaction.atomic():
        for lead in leads:
            if to_add:
                lead.tags.add(*to_add)
            if to_remove:
                lead.tags.remove(*to_remove)
    return len(leads)


# --- Lead Upsert (dedupe + merge) ---


# Hosts shared by many organizations (link hubs, socials, ticketing, maps): never a dedupe key
AGGREGATOR_HOSTS: tuple[str, ...] = (
    "linktr.ee",
    "instagram.com",
    "facebook.com",
    "fb.com",
    "ra.co",
    "bsky.app",
    "linkedin.com",
    "tiktok.com",
    "beacons.ai",
    "lnk.bio",
    "carrd.co",
    "t.me",
    "wa.me",
    "maps.app.goo.gl",
)


def _is_aggregator(host: str, path: str) -> bool:
    """True for hosts/paths that identify a platform rather than one organization."""
    if any(host == h or host.endswith(f".{h}") for h in AGGREGATOR_HOSTS):
        return True
    if host.startswith("eventbrite.") or ".eventbrite." in host:
        return True
    is_google = host == "google.com" or host.startswith("google.") or host.endswith(".google.com")
    return is_google and (path.startswith("/maps") or host.startswith("maps."))


def normalize_website(url: str) -> str:
    """Normalise a website to ``host/path`` (no scheme, www, query or trailing slash; host lowercased).

    Returns "" for empty input and for aggregator/social hosts, which must never be used for matching.
    """
    url = url.strip()
    if not url:
        return ""
    try:
        parsed = urlparse(url if "//" in url else f"//{url}")
        host = (parsed.hostname or "").lower().removeprefix("www.")
    except ValueError:
        return ""
    path = parsed.path.rstrip("/")
    if not host or _is_aggregator(host, path):
        return ""
    return f"{host}{path}"


def _leads_with_merged_identity(field: str, value: str) -> list[Lead]:
    """Leads that absorbed a merged-away lead owning ``value`` for ``field`` ("external_ref" or a handle field)."""
    wanted = value.strip().lower()
    found = []
    for lead in (
        Lead.objects.exclude(merged_external_refs=[])
        if field == "external_ref"
        else Lead.objects.exclude(merged_identities={})
    ):
        values = lead.merged_external_refs if field == "external_ref" else lead.merged_identities.get(field, [])
        if wanted in (str(v).strip().lower() for v in values):
            found.append(lead)
    return found


def _match_external_ref(ref: str) -> Lead | None:
    """Lead owning ``ref`` directly, else one that absorbed a lead owning it through a merge (do-not-contact first)."""
    lead = Lead.objects.filter(external_ref=ref).first()
    if lead:
        return lead
    merged = _leads_with_merged_identity("external_ref", ref)
    return next((x for x in merged if x.do_not_contact), merged[0] if merged else None)


def _match_exact(field: str, value: str) -> tuple[Contact | None, Lead] | None:
    """Case-insensitive exact match on a strong identity key (Contact rows first, then Lead columns).

    Strong keys are never vetoed by external_ref. If several leads match, a do-not-contact one wins so a
    suppressed lead can never be bypassed by a duplicate.
    """
    candidates: list[tuple[Contact | None, Lead]] = []
    if field in CONTACT_FIELDS:
        candidates += [
            (c, c.lead) for c in Contact.objects.select_related("lead").filter(**{f"{field}__iexact": value})
        ]
    candidates += [(None, lead) for lead in Lead.objects.filter(**{f"{field}__iexact": value})]
    if field in MERGED_IDENTITY_FIELDS:
        candidates += [(None, lead) for lead in _leads_with_merged_identity(field, value)]
    return next((c for c in candidates if c[1].do_not_contact), candidates[0] if candidates else None)


def _match_website(value: str, ok: t.Callable[[Lead], bool]) -> tuple[Contact | None, Lead] | None:
    """Match on a normalised website; stored values are normalised on the fly."""
    norm = normalize_website(value)
    if not norm:
        return None
    host = norm.split("/")[0]
    for contact in Contact.objects.select_related("lead").filter(website__icontains=host):
        if normalize_website(contact.website) == norm and ok(contact.lead):
            return contact, contact.lead
    for lead in Lead.objects.filter(website__icontains=host):
        if normalize_website(lead.website) == norm and ok(lead):
            return None, lead
    return None


def find_existing_lead(data: LeadUpsertIn, city: City | None) -> tuple[Contact | None, Lead | None, str | None]:
    """Find the lead an incoming record refers to.

    Order: external_ref, then each contact method / handle, then name+city. Exact matches on strong keys
    (email, phone, instagram, telegram, bluesky, facebook, linkedin, whatsapp) win regardless of external_ref,
    since the same organisation found on another source arrives with a different ref. Only the weak keys
    (website, name+city) are vetoed by a different non-empty external_ref on the candidate.

    Returns:
        Tuple of (matched_contact, lead, matched_on). matched_contact is set only on a Contact-row match;
        matched_on is the key name ("external_ref", "email", ..., "name_city"), or None if nothing matched.
    """
    ref = data.external_ref

    def ok(lead: Lead) -> bool:
        return not (ref and lead.external_ref and lead.external_ref != ref)

    ref_lead = _match_external_ref(ref) if ref else None
    if ref_lead:
        return None, ref_lead, "external_ref"

    for field in LEAD_MATCH_FIELDS:
        value = (getattr(data, field) or "").strip()
        if not value:
            continue
        found = _match_website(value, ok) if field == "website" else _match_exact(field, value)
        if found:
            return found[0], found[1], field

    if city is not None:
        for candidate in Lead.objects.filter(name__iexact=data.name, city=city):
            if ok(candidate):
                return None, candidate, "name_city"
    return None, None, None


def _merge_contact_methods(lead: Lead, matched: Contact | None, data: LeadUpsertIn) -> None:
    """Mirror incoming contact methods onto Contacts: fill blanks, or add a secondary for a new method."""
    incoming = {f: getattr(data, f) for f in CONTACT_FIELDS if getattr(data, f)}
    if not incoming:
        return
    target = matched or lead.contacts.filter(is_primary=True).first()
    shares = target is not None and any(
        (getattr(target, f) or "").strip().lower() == v.strip().lower() for f, v in incoming.items()
    )
    if target is None:
        Contact.objects.create(lead=lead, name="Primary", is_primary=True, **incoming)
    elif matched is not None or shares:
        for field, value in incoming.items():
            if not getattr(target, field):
                setattr(target, field, value)
        target.save()
    else:
        Contact.objects.create(lead=lead, name=data.name or "Contact", is_primary=False, **incoming)


def merge_lead_data(lead: Lead, matched: Contact | None, data: LeadUpsertIn) -> Lead:
    """Merge incoming data into an existing lead.

    Only blank fields are filled; status, temperature, value and last_contact are never touched.
    Tags and ticketing platforms are merged additively.
    """
    for field in LEAD_FILL_FIELDS:
        incoming = getattr(data, field)
        if incoming and not getattr(lead, field):
            if field == "external_ref":
                _ensure_external_ref_free(lead, incoming)
            setattr(lead, field, incoming)
    if data.do_not_contact:
        lead.do_not_contact = True
        lead.do_not_contact_reason = lead.do_not_contact_reason or data.do_not_contact_reason
        sync_do_not_contact_timestamp(lead)
    if data.lead_type and not lead.lead_type:
        lead.lead_type = get_or_create_lead_type(data.lead_type)
    if data.city and not lead.city:
        lead.city = get_or_create_city(data.city)
    lead.ticketing_platforms = list(dict.fromkeys([*(lead.ticketing_platforms or []), *data.ticketing_platforms]))
    lead.save()
    suppress_outreach(lead)

    _merge_contact_methods(lead, matched, data)
    if data.tags:
        lead.tags.add(*get_or_create_tags(data.tags))
    return lead


def upsert_lead(data: LeadUpsertIn) -> tuple[Lead, bool, str | None]:
    """Create a lead or merge into the existing one it matches (idempotent for a given external_ref).

    Returns:
        Tuple of (lead, created, matched_on); matched_on is None when a lead was created.
    """
    city = get_or_create_city(data.city) if data.city else None
    matched, lead, matched_on = find_existing_lead(data, city)
    if lead is None:
        try:
            with transaction.atomic():
                return create_lead(data), True, None
        except IntegrityError:
            # Lost a race on external_ref: the other writer's lead is now the match
            matched, lead, matched_on = find_existing_lead(data, city)
            if lead is None:
                raise
    if lead.do_not_contact:
        return lead, False, matched_on  # suppressed: change nothing
    return merge_lead_data(lead, matched, data), False, matched_on


# --- Contact Functions ---


def _demote_existing_primary(lead: Lead, exclude_pk: int | None = None) -> None:
    """Clear is_primary on any existing primary contact for a lead (except exclude_pk)."""
    qs = lead.contacts.filter(is_primary=True)
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    qs.update(is_primary=False)


def create_contact(data: ContactIn) -> Contact:
    """Create a new contact for a lead.

    If is_primary=True, any existing primary contact is demoted atomically.

    Raises:
        HttpError: 404 if the lead doesn't exist.
    """
    try:
        lead = Lead.objects.get(id=data.lead_id)
    except Lead.DoesNotExist:
        raise HttpError(404, f"Lead with id {data.lead_id} not found")

    fields = data.model_dump(exclude={"lead_id"})
    with transaction.atomic():
        if data.is_primary:
            _demote_existing_primary(lead)
        return Contact.objects.create(lead=lead, **fields)


def update_contact(contact: Contact, data: ContactIn) -> Contact:
    """Update a contact (full replacement).

    Changing lead_id moves the contact to a different lead.
    """
    if contact.lead_id != data.lead_id:
        if not Lead.objects.filter(id=data.lead_id).exists():
            raise HttpError(404, f"Lead with id {data.lead_id} not found")
        contact.lead_id = data.lead_id

    fields = data.model_dump(exclude={"lead_id"})
    with transaction.atomic():
        if data.is_primary:
            _demote_existing_primary(contact.lead, exclude_pk=contact.pk)
        for field, value in fields.items():
            setattr(contact, field, value)
        contact.save()
    return contact


def patch_contact(contact: Contact, data: ContactPatch) -> Contact:
    """Partially update a contact."""
    updates = data.model_dump(exclude_unset=True)
    with transaction.atomic():
        if updates.get("is_primary"):
            _demote_existing_primary(contact.lead, exclude_pk=contact.pk)
        for field, value in updates.items():
            setattr(contact, field, value)
        contact.save()
    return contact


def set_primary_contact(contact: Contact) -> Contact:
    """Mark a contact as primary for its lead, demoting any existing primary."""
    with transaction.atomic():
        _demote_existing_primary(contact.lead, exclude_pk=contact.pk)
        if not contact.is_primary:
            contact.is_primary = True
            contact.save(update_fields=["is_primary", "updated_at"])
    return contact


# --- Action Functions ---


def create_action(data: ActionIn) -> Action:
    """Create a new action.

    Actions always start with PENDING status.

    Raises:
        HttpError: 404 if the lead doesn't exist.
    """
    try:
        lead = Lead.objects.get(id=data.lead_id)
    except Lead.DoesNotExist:
        raise HttpError(404, f"Lead with id {data.lead_id} not found")
    return Action.objects.create(
        lead=lead,
        name=data.name,
        notes=data.notes,
        due_date=data.due_date,
    )


def update_action(action: Action, data: ActionIn) -> Action:
    """Update an action (full replacement).

    Note: status is not changed via PUT. Use PATCH to update status.

    Raises:
        HttpError: 404 if the lead doesn't exist.
    """
    # Validate lead exists
    if not Lead.objects.filter(id=data.lead_id).exists():
        raise HttpError(404, f"Lead with id {data.lead_id} not found")
    action.lead_id = data.lead_id
    action.name = data.name
    action.notes = data.notes
    action.due_date = data.due_date
    action.save()
    return action


def patch_action(action: Action, data: ActionPatch) -> Action:
    """Partially update an action."""
    data_dict = data.model_dump(exclude_unset=True)
    for field, value in data_dict.items():
        setattr(action, field, value)
    _handle_action_completion(action)
    action.save()
    return action


def _handle_action_completion(action: Action) -> None:
    """Set completed_at when status changes to COMPLETED."""
    if action.status == Action.Status.COMPLETED and action.completed_at is None:
        action.completed_at = timezone.now()
    elif action.status != Action.Status.COMPLETED:
        action.completed_at = None


# --- City Functions ---


def create_city(data: CityIn) -> City:
    """Create a new city.

    Raises:
        HttpError: 400 if a city with the same name and country already exists.
    """
    if City.objects.filter(name__iexact=data.name, country__iexact=data.country).exists():
        raise HttpError(400, f"City '{data.name}' in '{data.country}' already exists")
    return City.objects.create(
        name=data.name,
        country=data.country,
        iso2=data.iso2.upper() if data.iso2 else "",
    )


def start_city_research(city: City) -> dict[str, t.Any]:
    """Start deep research for a city.

    Creates a ResearchJob and queues it for processing via Celery.

    Returns:
        Dict with job_id and status.

    Raises:
        ValueError: If there's already an active research job for this city.
    """
    from leads.tasks import queue_research

    return queue_research(city.id)


# --- ResearchJob Functions ---


def create_research_job(data: ResearchJobIn) -> ResearchJob:
    """Create a new research job for a city.

    The job is created with NOT_STARTED status. Use run_research_job() to start it.

    Raises:
        HttpError: 404 if the city doesn't exist.
        HttpError: 400 if there's already an active research job for this city.
    """
    try:
        city = City.objects.get(id=data.city_id)
    except City.DoesNotExist:
        raise HttpError(404, f"City with id {data.city_id} not found")

    # Check for existing active jobs
    active_statuses = [ResearchJob.Status.PENDING, ResearchJob.Status.RUNNING]
    if ResearchJob.objects.filter(city=city, status__in=active_statuses).exists():
        raise HttpError(400, f"Research already active for {city}")

    return ResearchJob.objects.create(city=city, status=ResearchJob.Status.NOT_STARTED)


def run_research_job(job: ResearchJob) -> dict[str, t.Any]:
    """Queue a research job for processing.

    Sets the job to PENDING and queues the start_research_job task.

    Returns:
        Dict with job_id, status, and message.

    Raises:
        HttpError: 400 if the job is not in a runnable state.
    """
    from leads.tasks import start_research_job

    allowed_statuses = {ResearchJob.Status.NOT_STARTED, ResearchJob.Status.FAILED}
    if job.status not in allowed_statuses:
        raise HttpError(400, f"Job #{job.id} is {job.get_status_display()}, cannot run")

    # Set to PENDING and clear interaction_id before queuing
    job.status = ResearchJob.Status.PENDING
    job.gemini_interaction_id = ""
    job.error = ""
    job.save()

    start_research_job.delay(job.id)

    return {"job_id": job.id, "status": "queued", "message": f"Job #{job.id} queued for processing"}


def reprocess_research_job(job: ResearchJob) -> dict[str, t.Any]:
    """Reprocess a research job that has raw_result.

    This retries parsing/lead creation without re-running Gemini research.

    Returns:
        Dict with job_id, status, leads_created, and message.

    Raises:
        HttpError: 400 if the job has no raw_result to reprocess.
    """
    from leads.tasks import reprocess_job

    if not job.raw_result:
        raise HttpError(400, f"Job #{job.id} has no raw_result to reprocess")

    result = reprocess_job(job.id)
    return {
        "job_id": job.id,
        "status": "completed",
        "leads_created": result["leads_created"],
        "message": f"Reprocessed job #{job.id}, created {result['leads_created']} leads",
    }


# --- Email Functions ---

# Regex to find unreplaced placeholders like {something}
PLACEHOLDER_PATTERN = re.compile(r"\{[^}]+\}")


def render_email_template(template: EmailTemplate, lead: Lead, contact: Contact | None = None) -> tuple[str, str]:
    """Render an email template with lead + contact data.

    Available placeholders:
    - {lead.name}, {lead.email}, {lead.phone}, {lead.company}
    - {lead.city}, {lead.lead_type}
    - {lead.instagram}, {lead.telegram}, {lead.website}

    Contact-scoped placeholders resolve from the given contact (or the lead's
    primary contact if not provided), falling back to the Lead-level field.

    Args:
        template: The EmailTemplate to render
        lead: The Lead to use for placeholder values
        contact: Optional Contact to prefer over the primary contact

    Returns:
        Tuple of (rendered_subject, rendered_body)
    """
    resolved_contact = contact or lead.contacts.filter(is_primary=True).first()

    def field(attr: str) -> str:
        if resolved_contact is not None:
            value = getattr(resolved_contact, attr, "")
            if value:
                return str(value)
        return str(getattr(lead, attr, "") or "")

    context = {
        "lead.name": lead.name or "",
        "lead.email": field("email"),
        "lead.phone": field("phone"),
        "lead.company": lead.company or "",
        "lead.city": str(lead.city) if lead.city else "",
        "lead.lead_type": str(lead.lead_type) if lead.lead_type else "",
        "lead.instagram": field("instagram"),
        "lead.telegram": field("telegram"),
        "lead.website": field("website"),
    }

    subject = template.subject
    body = template.body

    for placeholder, value in context.items():
        subject = subject.replace("{" + placeholder + "}", value)
        body = body.replace("{" + placeholder + "}", value)

    return subject, body


def validate_no_placeholders(subject: str, body: str) -> list[str]:
    """Check if there are any unreplaced placeholders in subject or body.

    Returns:
        List of unreplaced placeholders found, empty if none.
    """
    placeholders = []
    placeholders.extend(PLACEHOLDER_PATTERN.findall(subject))
    placeholders.extend(PLACEHOLDER_PATTERN.findall(body))
    return placeholders


def _get_gmail_connection(user: User | None) -> GmailConnection | None:
    """Get active Gmail connection for a user, if any."""
    if not isinstance(user, User):
        return None
    try:
        return GmailConnection.objects.get(user=user, is_active=True)
    except GmailConnection.DoesNotExist:
        return None


def _resolve_from_email(gmail_connection: GmailConnection | None) -> str:
    """Determine the from_email based on Gmail connection status."""
    if gmail_connection:
        user = gmail_connection.user
        full_name = user.get_full_name()
        if full_name:
            return f"{full_name} <{gmail_connection.email}>"
        return gmail_connection.email
    return str(settings.DEFAULT_FROM_EMAIL)


def _send_via_smtp(
    subject: str,
    body: str,
    from_email: str,
    to: list[str],
    bcc: list[str] | None,
) -> None:
    """Send an email via Django's SMTP backend."""
    email = EmailMessage(
        subject=subject,
        body=body,
        from_email=from_email,
        to=to,
        bcc=bcc if bcc else None,
    )
    email.content_subtype = "html"
    email.send(fail_silently=False)


def _plain(html: str) -> str:
    """Tags stripped and whitespace removed, to compare HTML snippets regardless of re-serialisation."""
    return re.sub(r"\s+|&nbsp;", "", re.sub(r"<[^>]+>", "", html))


def append_signature(body: str, user: User | None) -> str:
    """Append the user's EmailSignature to an outgoing HTML body, wrapped in a ``data-revel-signature`` marker.

    No-op without a user or with an empty signature. Idempotent: skipped when the marker is already in the
    body (the admin editor pre-fills the same marked block); legacy bodies without the marker fall back to
    comparing the signature's text with tags and whitespace stripped.
    """
    if not isinstance(user, User):
        return body
    signature = EmailSignature.objects.filter(user=user).values_list("body", flat=True).first()
    if not signature or not signature.strip():
        return body
    if SIGNATURE_MARKER in body:
        return body
    if _plain(signature) and _plain(signature) in _plain(body):
        return body
    return f"{body}{SIGNATURE_SEPARATOR}<div {SIGNATURE_MARKER}>{signature}</div>"


def _answers_follow_up(action: Action, today: date) -> bool:
    """Whether a touch sent today answers this open action.

    Auto-created follow-ups always do; hand-written "follow up ..." ones only once they are due.
    """
    if action.name in AUTO_FOLLOW_UP_NAMES and action.notes.startswith(AUTO_FOLLOW_UP_NOTES_PREFIX):
        return True
    if not action.name.lower().startswith(HAND_FOLLOW_UP_PREFIXES):
        return False
    return action.due_date is not None and action.due_date <= today


def _next_follow_up_days(lead: Lead) -> int | None:
    """Days until the next follow-up, counting the touch just sent (None: stop chasing)."""
    if lead.do_not_contact:  # suppressed while the send was in flight
        return None
    if lead.status != Lead.Status.CONTACTED:
        return FOLLOW_UP_DAYS
    touches = (
        lead.messages.filter(status=OutreachMessage.Status.SENT).count()
        + lead.emails_sent.filter(status=EmailSent.Status.SENT).count()
    )
    if touches > len(CONTACTED_FOLLOW_UP_DAYS):
        return None
    return CONTACTED_FOLLOW_UP_DAYS[touches - 1]


def _record_touch(lead: Lead, follow_up_name: str, follow_up_notes: str) -> None:
    """Lead/action side effects of a sent DM or email.

    The touch must already be saved as SENT and ``lead`` must be a freshly read, locked row. Sets last_contact,
    moves a `new` or `qualified` lead to `contacted`, closes the follow-ups this touch answers and schedules the
    next one.
    """
    today = timezone.localdate()
    lead.last_contact = today
    update_fields = ["last_contact", "updated_at"]
    if lead.status in (Lead.Status.NEW, Lead.Status.QUALIFIED):
        lead.status = Lead.Status.CONTACTED
        update_fields.append("status")
    lead.save(update_fields=update_fields)

    for action in lead.actions.filter(status__in=[Action.Status.PENDING, Action.Status.IN_PROGRESS]):
        if _answers_follow_up(action, today):
            action.status = Action.Status.COMPLETED
            _handle_action_completion(action)
            action.save(update_fields=["status", "completed_at", "updated_at"])

    days = _next_follow_up_days(lead)
    if days is not None:
        Action.objects.create(
            lead=lead, name=follow_up_name, notes=follow_up_notes, due_date=today + timedelta(days=days)
        )


def _apply_sent_effects(lead: Lead, email_sent: EmailSent) -> None:
    """Side effects of a sent email: ``_record_touch`` with the email follow-up (``lead`` must be locked)."""
    _record_touch(lead, EMAIL_FOLLOW_UP_NAME, f"{AUTO_FOLLOW_UP_NOTES_PREFIX}email #{email_sent.pk}")


class EmailNotRecordedError(ValueError):
    """The email was delivered but could not be recorded as sent. Never retry it."""


def _refuse_duplicate_send(lead: Lead, subject: str, to: list[str]) -> None:
    """Refuse to send over an unfinished send, or to repeat an email that just went out (call under the lead lock).

    A second click waits on the lock until the first request commits, and by then the first email is SENT.
    """
    pending = lead.emails_sent.filter(status=EmailSent.Status.PENDING).first()
    if pending is not None:
        raise ValueError(
            f"A send to this lead is still pending (email #{pending.pk}, started "
            f"{pending.created_at:%Y-%m-%d %H:%M}). Check Gmail's Sent folder, then resolve it under Sent Emails "
            "(Mark sent / Mark failed) first."
        )
    since = timezone.now() - timedelta(minutes=DUPLICATE_SEND_MINUTES)
    same = lead.emails_sent.filter(status=EmailSent.Status.SENT, subject=subject, to=to, sent_at__gte=since).first()
    if same is not None:
        raise ValueError(f"This email was just sent to {', '.join(to)} (email #{same.pk}); it was not sent again.")


def send_email_to_lead(  # noqa: PLR0913
    lead: Lead,
    subject: str,
    body: str,
    to: list[str],
    bcc: list[str] | None = None,
    template: EmailTemplate | None = None,
    user: User | None = None,
    contact: Contact | None = None,
) -> EmailSent:
    """Send an email to a lead and log it.

    If user is provided, requires an active Gmail connection — no SMTP fallback — and appends that user's
    EmailSignature to the body (see ``append_signature``; idempotent). If user is None, sends via SMTP unchanged.

    Args:
        lead: The Lead receiving the email
        subject: Rendered subject line
        body: Rendered email body
        to: List of recipient email addresses
        bcc: Optional list of BCC email addresses
        template: Optional EmailTemplate used (for reference)
        user: Optional User who initiated the send (for Gmail OAuth lookup)
        contact: Optional Contact this email is addressed to (recorded on EmailSent)

    Returns:
        EmailSent record

    Raises:
        ValueError: If there are unreplaced placeholders, user has no Gmail connection, another send to this lead is
            unfinished, or the same email just went out
        EmailNotRecordedError: If the email was delivered but could not be recorded as sent
    """
    from leads.gmail import get_gmail_credentials, send_email_via_gmail

    refuse_if_do_not_contact(lead)

    # Validate no placeholders remain
    unreplaced = validate_no_placeholders(subject, body)
    if unreplaced:
        raise ValueError(f"Unreplaced placeholders found: {', '.join(unreplaced)}")

    gmail_connection = _get_gmail_connection(user)

    # Require Gmail connection when sending as a user
    if user and isinstance(user, User) and not gmail_connection:
        raise ValueError("Gmail account not connected. Please connect your Gmail before sending emails.")

    body = append_signature(body, user)

    from_email = _resolve_from_email(gmail_connection)
    bcc = bcc or []

    # The checks and our own PENDING row share one transaction under the lead lock. In a Celery worker it commits before
    # the email goes out; in a request the lock is held to the end, so a second request sees the finished send.
    with transaction.atomic():
        refuse_if_do_not_contact(Lead.objects.select_for_update().get(pk=lead.pk))
        _refuse_duplicate_send(lead, subject, to)
        email_sent = EmailSent.objects.create(
            lead=lead,
            contact=contact,
            template=template,
            from_email=from_email,
            to=to,
            bcc=bcc,
            subject=subject,
            body=body,
            status=EmailSent.Status.PENDING,
            sent_by=user if isinstance(user, User) else None,
        )

    try:
        if gmail_connection:
            credentials = get_gmail_credentials(gmail_connection)
            send_email_via_gmail(credentials, from_email, to, subject, body, bcc or None)
        else:
            _send_via_smtp(subject, body, from_email, to, bcc)
    except Exception as e:
        email_sent.status = EmailSent.Status.FAILED
        email_sent.error_message = str(e)
        email_sent.save()
        raise

    # Delivered: from here on an error must never mark the email FAILED (that invites a resend). If this save fails, the
    # row stays PENDING and blocks resends until someone checks Gmail's Sent folder. One gap is left: if the database
    # connection itself is lost inside a request, the uncommitted PENDING row is lost with it.
    try:
        with transaction.atomic():
            email_sent.status = EmailSent.Status.SENT
            email_sent.sent_at = timezone.now()
            email_sent.save()
    except Exception as e:
        logger.exception("Email #%s to lead %s was sent but could not be recorded as sent", email_sent.pk, lead.pk)
        raise EmailNotRecordedError(
            f"The email to {', '.join(to)} WAS sent, but could not be recorded. Do not send it again: check Gmail's "
            "Sent folder, then resolve it under Sent Emails."
        ) from e

    try:
        with transaction.atomic():
            _apply_sent_effects(Lead.objects.select_for_update().get(pk=lead.pk), email_sent)
        # Callers may save their instance later: don't let it undo the update
        lead.refresh_from_db(fields=["status", "last_contact", "updated_at"])
    except Exception:
        logger.exception("Bookkeeping failed after email #%s to lead %s was sent", email_sent.pk, lead.pk)

    return email_sent


def create_email_template(data: EmailTemplateIn) -> EmailTemplate:
    """Create a new email template."""
    return EmailTemplate.objects.create(**data.model_dump())


def update_email_template(template: EmailTemplate, data: EmailTemplateIn) -> EmailTemplate:
    """Update an email template (full replacement)."""
    for field, value in data.model_dump().items():
        setattr(template, field, value)
    template.save()
    return template


def patch_email_template(template: EmailTemplate, data: EmailTemplatePatch) -> EmailTemplate:
    """Partially update an email template."""
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(template, field, value)
    template.save()
    return template


# --- Email Draft Functions ---


def _resolve_draft_contact(lead: Lead, contact_id: int | None) -> Contact | None:
    """Resolve the contact for a draft: explicit id > primary > None."""
    if contact_id:
        return get_object_or_404(Contact, pk=contact_id, lead=lead)
    return lead.contacts.filter(is_primary=True).first()


def _default_draft_recipients(contact: Contact | None, lead: Lead) -> list[str]:
    """Default recipient list based on resolved contact, then lead."""
    if contact and contact.email:
        return [contact.email]
    if lead.email:
        return [lead.email]
    return []


def _resolve_user_by_email(email: str) -> User:
    """Look up a user by email (case-insensitive).

    Raises:
        HttpError: 404 if no user has that email.
    """
    user = User.objects.filter(email__iexact=email).first()
    if user is None:
        raise HttpError(404, f"User with email {email} not found")
    return user


def create_email_draft(data: EmailDraftIn) -> EmailDraft:
    """Create a new email draft.

    Args:
        data: EmailDraftIn with lead_id, subject, body, etc.

    Returns:
        EmailDraft record

    Raises:
        Http404: If lead, template, or contact not found
    """
    lead = get_object_or_404(Lead, pk=data.lead_id)
    template = get_object_or_404(EmailTemplate, pk=data.template_id) if data.template_id else None
    contact = _resolve_draft_contact(lead, data.contact_id)
    refuse_if_do_not_contact(lead)
    assigned_to = _resolve_user_by_email(data.assigned_to_email) if data.assigned_to_email else None

    return EmailDraft.objects.create(
        lead=lead,
        contact=contact,
        template=template,
        assigned_to=assigned_to,
        from_email=data.from_email or _resolve_from_email(_get_gmail_connection(assigned_to)),
        to=data.to or _default_draft_recipients(contact, lead),
        bcc=data.bcc,
        subject=data.subject,
        body=data.body,
        humanized_hash=data.humanized_hash,
        batch=data.batch,
    )


def update_email_draft(draft: EmailDraft, data: EmailDraftIn) -> EmailDraft:
    """Update an email draft (full replacement).

    Args:
        draft: The EmailDraft to update
        data: EmailDraftIn with new values

    Returns:
        Updated EmailDraft record

    Raises:
        Http404: If lead, template, or contact not found
    """
    new_lead = get_object_or_404(Lead, pk=data.lead_id)
    if new_lead.pk != draft.lead_id:
        refuse_if_do_not_contact(new_lead)
    draft.lead = new_lead
    draft.template = get_object_or_404(EmailTemplate, pk=data.template_id) if data.template_id else None
    draft.contact = _resolve_draft_contact(draft.lead, data.contact_id)
    draft.assigned_to = _resolve_user_by_email(data.assigned_to_email) if data.assigned_to_email else None
    draft.from_email = data.from_email or _resolve_from_email(_get_gmail_connection(draft.assigned_to))
    draft.to = data.to or _default_draft_recipients(draft.contact, draft.lead)
    draft.bcc = data.bcc
    draft.subject = data.subject
    draft.body = data.body
    draft.humanized_hash = data.humanized_hash
    draft.batch = data.batch
    draft.save()
    return draft


def patch_email_draft(draft: EmailDraft, data: EmailDraftPatch) -> EmailDraft:
    """Partially update an email draft.

    Args:
        draft: The EmailDraft to update
        data: EmailDraftPatch with fields to update

    Returns:
        Updated EmailDraft record

    Raises:
        Http404: If template or contact not found
    """
    for field, value in data.model_dump(exclude_unset=True).items():
        if field == "template_id":
            draft.template = get_object_or_404(EmailTemplate, pk=value) if value else None
        elif field == "contact_id":
            if value is None:
                draft.contact = None
            else:
                draft.contact = get_object_or_404(Contact, pk=value, lead=draft.lead)
        elif field == "assigned_to_email":
            draft.assigned_to = _resolve_user_by_email(value) if value else None
        else:
            setattr(draft, field, value)
    draft.save()
    return draft


def _ensure_may_send_draft(draft: EmailDraft, user: User | None) -> None:
    """Only the assignee (or a superuser acting explicitly) may send an assigned draft.

    Sending always uses the acting user's own Gmail connection, never anyone else's.

    Raises:
        HttpError: 403 if the draft is assigned to someone else, or to someone and there is no acting user.
    """
    assignee = draft.assigned_to
    if assignee is None:
        return
    if not isinstance(user, User):
        raise HttpError(403, f"Draft is assigned to {assignee.email}; it must be sent by them from the admin")
    if user.pk != assignee.pk and not user.is_superuser:
        raise HttpError(403, f"Draft is assigned to {assignee.email}; only they (or a superuser) can send it")


def send_email_draft(draft: EmailDraft, user: User | None = None) -> EmailSent:
    """Send an email draft.

    Creates EmailSent record, updates the lead and its follow-ups (see ``_record_touch``), and deletes the draft.

    Args:
        draft: The EmailDraft to send
        user: Optional User who initiated the send (for Gmail OAuth lookup)

    Returns:
        EmailSent record

    Raises:
        ValueError: If there are unreplaced placeholders in subject or body
    """
    refuse_if_do_not_contact(draft.lead)
    _ensure_may_send_draft(draft, user)

    # Validate no placeholders remain
    errors = validate_no_placeholders(draft.subject, draft.body)
    if errors:
        raise ValueError(f"Unreplaced placeholders found: {', '.join(errors)}")

    # Send the email using existing function
    email_sent = send_email_to_lead(
        lead=draft.lead,
        subject=draft.subject,
        body=draft.body,
        to=draft.to,
        bcc=draft.bcc or None,
        template=draft.template,
        user=user,
        contact=draft.contact,
    )

    # Delete the draft after successful send
    draft.delete()

    return email_sent


def save_email_as_draft(  # noqa: PLR0913
    lead: Lead,
    subject: str,
    body: str,
    to: list[str],
    bcc: list[str] | None = None,
    template: EmailTemplate | None = None,
    draft_id: int | None = None,
    user: User | None = None,
    contact: Contact | None = None,
) -> EmailDraft:
    """Save email form data as a draft.

    Called from admin send_email view when "Save as Draft" is clicked.
    If draft_id is provided, updates the existing draft instead of creating a new one.

    Args:
        lead: The Lead this draft is for
        subject: Email subject
        body: Email body
        to: List of recipient email addresses
        bcc: Optional list of BCC email addresses
        template: Optional EmailTemplate used
        draft_id: Optional ID of existing draft to update
        user: Optional User (for resolving from_email via Gmail connection)
        contact: Optional Contact this draft targets (defaults to lead's primary contact)

    Returns:
        EmailDraft record (created or updated)

    Raises:
        Http404: If draft_id is invalid or belongs to a different lead
    """
    refuse_if_do_not_contact(lead)
    from_email = _resolve_from_email(_get_gmail_connection(user))

    resolved_contact = contact if contact is not None else lead.contacts.filter(is_primary=True).first()

    if draft_id:
        # Validate draft exists AND belongs to this lead
        draft = get_object_or_404(EmailDraft, pk=draft_id, lead=lead)
        draft.template = template
        draft.contact = resolved_contact
        draft.from_email = from_email
        draft.assigned_to = draft.assigned_to or (user if isinstance(user, User) else None)
        draft.to = to
        draft.bcc = bcc or []
        draft.subject = subject
        draft.body = body
        draft.save()
        return draft

    return EmailDraft.objects.create(
        lead=lead,
        contact=resolved_contact,
        template=template,
        from_email=from_email,
        assigned_to=user if isinstance(user, User) else None,
        to=to,
        bcc=bcc or [],
        subject=subject,
        body=body,
    )


# --- Outreach Message Functions ---


def create_outreach_message(data: OutreachMessageIn) -> OutreachMessage:
    """Create an outreach message in `draft` status. Never sends anything.

    Raises:
        Http404: If the lead doesn't exist.
        HttpError: 404 if assigned_to_email matches no user.
    """
    lead = get_object_or_404(Lead, pk=data.lead_id)
    refuse_if_do_not_contact(lead)
    assigned_to = _resolve_user_by_email(data.assigned_to_email) if data.assigned_to_email else None
    return OutreachMessage.objects.create(
        lead=lead,
        channel=data.channel,
        text=data.text,
        assigned_to=assigned_to,
        humanized_hash=data.humanized_hash,
        batch=data.batch,
    )


def update_outreach_message(message: OutreachMessage, data: OutreachMessageIn) -> OutreachMessage:
    """Update an outreach message (full replacement of its input fields)."""
    new_lead = get_object_or_404(Lead, pk=data.lead_id)
    if new_lead.pk != message.lead_id:
        refuse_if_do_not_contact(new_lead)
    message.lead = new_lead
    message.channel = data.channel
    message.text = data.text
    message.assigned_to = _resolve_user_by_email(data.assigned_to_email) if data.assigned_to_email else None
    message.humanized_hash = data.humanized_hash
    message.batch = data.batch
    message.save()
    return message


def patch_outreach_message(message: OutreachMessage, data: OutreachMessagePatch) -> OutreachMessage:
    """Partially update an outreach message."""
    for field, value in data.model_dump(exclude_unset=True).items():
        if field == "assigned_to_email":
            message.assigned_to = _resolve_user_by_email(value) if value else None
        elif value is not None:
            setattr(message, field, value)
    message.save()
    return message


def mark_message_sent(message: OutreachMessage, user: User | None = None) -> OutreachMessage:
    """Record that a human sent this message by hand.

    Sets status/sent_at/sent_by, bumps the lead's last_contact to today, moves a `new` or `qualified` lead to
    `contacted` (later statuses are never downgraded), closes the follow-ups it answers and schedules the next one
    (see ``_record_touch``). Idempotent for already-sent messages.
    """
    with transaction.atomic():
        # Lock the row and re-check, so a concurrent/stale second call creates no second follow-up
        list(OutreachMessage.objects.select_for_update().filter(pk=message.pk))
        message.refresh_from_db()
        if message.status == OutreachMessage.Status.SENT:
            return message
        refuse_if_do_not_contact(message.lead)
        message.status = OutreachMessage.Status.SENT
        message.sent_at = timezone.now()
        message.sent_by = user if isinstance(user, User) else None
        message.save()

        # Re-read the lead so a stale in-memory status can never cause a downgrade
        lead = Lead.objects.select_for_update().get(pk=message.lead_id)
        _record_touch(
            lead,
            DM_FOLLOW_UP_NAME.format(channel=message.get_channel_display()),
            f"{AUTO_FOLLOW_UP_NOTES_PREFIX}outreach message #{message.pk}",
        )
    return message


def mark_message_skipped(message: OutreachMessage) -> OutreachMessage:
    """Mark a message as skipped (no lead side effects).

    Raises:
        ValueError: If the message was already sent.
    """
    if message.status == OutreachMessage.Status.SENT:
        raise ValueError("Cannot skip a message that was already sent")
    message.status = OutreachMessage.Status.SKIPPED
    message.save(update_fields=["status", "updated_at"])
    return message


# --- Lead merge (duplicate resolution) ---

MERGE_MAX_LEADS = 20
# Funnel order, least to most advanced. "lost" is handled separately.
STATUS_FUNNEL: tuple[str, ...] = (
    Lead.Status.NEW,
    Lead.Status.CONTACTED,
    Lead.Status.REPLIED,
    Lead.Status.QUALIFIED,
    Lead.Status.CALL_BOOKED,
    Lead.Status.DEMO_DONE,
    Lead.Status.ORG_CREATED,
    Lead.Status.FIRST_EVENT_LIVE,
    Lead.Status.CONVERTED,
)
TEMPERATURE_ORDER: tuple[str, ...] = (Lead.Temperature.COLD, Lead.Temperature.WARM, Lead.Temperature.HOT)
# Plain Lead columns copied from the others onto the primary only while the primary's value is blank
MERGE_FILL_FIELDS: tuple[str, ...] = (
    "company",
    "email",
    "phone",
    "telegram",
    "instagram",
    "website",
    "bluesky",
    "facebook",
    "linkedin",
    "whatsapp",
    "source",
)
MERGE_FILL_RELATIONS: tuple[str, ...] = ("lead_type", "city")
REVIEW_GROUP_PREFIX = "review:duplicate-"
REVIEW_GENERIC_TAG = "review:duplicates"
PHONE_MATCH_MIN_DIGITS = 8
CHANGE_REASON_MAX = 100  # simple_history's history_change_reason column


class MergeError(ValueError):
    """Raised when a set of leads cannot be merged."""


def status_rank(status: str) -> int:
    """Position of a status along the funnel (-1 for lost), used to compare how advanced leads are."""
    return STATUS_FUNNEL.index(status) if status in STATUS_FUNNEL else -1


def _filled_identities(lead: Lead) -> int:
    """How many identity fields (contact methods, handles, external_ref) are filled on the lead."""
    return sum(1 for field in (*LEAD_MATCH_FIELDS, "external_ref") if getattr(lead, field))


def pick_default_primary(leads: t.Sequence[Lead]) -> Lead:
    """Pick the lead to keep: a do-not-contact one first, then most advanced status, most identities, oldest."""
    return min(
        leads,
        key=lambda lead: (
            not lead.do_not_contact,
            -status_rank(lead.status),
            -_filled_identities(lead),
            lead.created_at,
            lead.pk,
        ),
    )


def _merged_status(primary: Lead, others: t.Sequence[Lead]) -> str:
    """Most advanced funnel status; a lost lead only counts when nobody got beyond "contacted"."""
    everyone = [primary, *others]
    best = max((lead.status for lead in everyone), key=status_rank)
    if not any(lead.status == Lead.Status.LOST for lead in everyone):
        return best
    if status_rank(best) > status_rank(Lead.Status.CONTACTED):
        return best
    return Lead.Status.LOST if primary.status == Lead.Status.NEW else str(primary.status)


def _merge_notes(primary: Lead, others: t.Sequence[Lead]) -> str:
    """Append each other lead's notes under a "Merged from" header (skipping text already present)."""
    notes = primary.notes
    for other in others:
        if not other.notes.strip():
            continue
        block = f"Merged from #{other.pk} ({other.name}): {other.notes.strip()}"
        if block not in notes:
            notes = f"{notes.rstrip()}\n\n{block}" if notes.strip() else block
    return notes


def _merge_lead_fields(primary: Lead, others: t.Sequence[Lead]) -> None:
    """Apply the field-by-field merge rules to ``primary`` in memory (nothing is saved)."""
    for field in MERGE_FILL_FIELDS:
        if not getattr(primary, field):
            setattr(primary, field, next((getattr(o, field) for o in others if getattr(o, field)), ""))
    if primary.lead_type_id is None:
        primary.lead_type = next((o.lead_type for o in others if o.lead_type_id), None)
    if primary.city_id is None:
        primary.city = next((o.city for o in others if o.city_id), None)

    primary.notes = _merge_notes(primary, others)
    platforms = list(primary.ticketing_platforms or [])
    for other in others:
        platforms.extend(p for p in (other.ticketing_platforms or []) if p not in platforms)
    primary.ticketing_platforms = platforms

    values = [lead.value for lead in (primary, *others) if lead.value is not None]
    primary.value = max(values) if values else None
    contacts = [lead.last_contact for lead in (primary, *others) if lead.last_contact is not None]
    primary.last_contact = max(contacts) if contacts else None
    primary.status = _merged_status(primary, others)
    primary.temperature = max((lead.temperature for lead in (primary, *others)), key=TEMPERATURE_ORDER.index)


def _merge_external_ref(primary: Lead, others: t.Sequence[Lead]) -> None:
    """Keep the primary's external_ref; otherwise adopt the first other's (cleared there first: it is unique)."""
    if primary.external_ref:
        return
    donor = next((o for o in others if o.external_ref), None)
    if donor is None:
        return
    Lead.objects.filter(pk=donor.pk).update(external_ref="")
    primary.external_ref = donor.external_ref


def _merge_do_not_contact(primary: Lead, others: t.Sequence[Lead]) -> None:
    """If any lead is suppressed the primary becomes suppressed (earliest stamp, reasons combined)."""
    suppressed = [lead for lead in (primary, *others) if lead.do_not_contact]
    if not suppressed:
        return
    primary.do_not_contact = True
    reasons: list[str] = []
    for lead in suppressed:
        reason = lead.do_not_contact_reason.strip()
        if reason and reason not in reasons:
            reasons.append(reason)
    primary.do_not_contact_reason = "; ".join(reasons)
    stamps = [lead.do_not_contact_at for lead in suppressed if lead.do_not_contact_at is not None]
    primary.do_not_contact_at = min(stamps) if stamps else None
    sync_do_not_contact_timestamp(primary)


CONFLICT_NOTE_FIELDS: tuple[str, ...] = (
    "external_ref",
    *LEAD_ONLY_MATCH_FIELDS,
    "email",
    "phone",
    "telegram",
    "instagram",
    "website",
    "company",
    "source",
)


def _differs(a: str, b: str) -> bool:
    return a.strip().lower() != b.strip().lower()


def _remember_identities(primary: Lead, other: Lead) -> None:
    """Record ``other``'s external_refs and lead-only handles on the primary when they differ from its own."""
    refs: list[str] = primary.merged_external_refs
    for ref in [other.external_ref, *(other.merged_external_refs or [])]:
        if ref and _differs(ref, primary.external_ref) and ref not in refs:
            refs.append(ref)
    for field in MERGED_IDENTITY_FIELDS:
        known: list[str] = primary.merged_identities.setdefault(field, [])
        for value in [getattr(other, field), *(other.merged_identities or {}).get(field, [])]:
            if value and _differs(value, getattr(primary, field)) and value not in known:
                known.append(value)


def _keep_contact_methods(primary: Lead, other: Lead) -> None:
    """Give ``other``'s lead-level contact methods a Contact row on the primary unless one already covers them."""
    for field in CONTACT_FIELDS:
        value = getattr(other, field)
        if not value or not _differs(value, getattr(primary, field)):
            continue
        probe = Contact(**{field: value})
        keys = _contact_keys(probe)
        existing = primary.contacts.all()
        covered = (
            any(keys & _contact_keys(c) for c in existing)
            if keys
            else any(not _differs(getattr(c, field), value) for c in existing)
        )
        if not covered:
            Contact.objects.create(lead=primary, name=other.name or "Merged", **{field: value})


def _note_conflicts(primary: Lead, other: Lead) -> None:
    """Append one note line listing every non-empty value of ``other`` that differs from the primary's."""
    lost = [
        f"{field}={getattr(other, field)}"
        for field in CONFLICT_NOTE_FIELDS
        if getattr(other, field) and _differs(getattr(other, field), getattr(primary, field))
    ]
    line = f"Merged from #{other.pk}: {', '.join(lost)}"
    if lost and line not in primary.notes:
        primary.notes = f"{primary.notes.rstrip()}\n\n{line}" if primary.notes.strip() else line


def _preserve_identities(primary: Lead, others: t.Sequence[Lead]) -> None:
    """Keep every non-empty value of a merged-away lead that did not make it onto the primary.

    external_refs and lead-only handles go to ``merged_external_refs`` / ``merged_identities`` (upsert matches on
    them, so a re-import resolves to the primary); contact methods become extra Contact rows; everything is also
    listed in the primary's notes. Call after contacts moved and before the others are deleted.
    """
    primary.merged_external_refs = list(primary.merged_external_refs or [])
    primary.merged_identities = {k: list(v) for k, v in (primary.merged_identities or {}).items()}
    for other in others:
        _remember_identities(primary, other)
        _keep_contact_methods(primary, other)
        _note_conflicts(primary, other)
    primary.merged_identities = {k: v for k, v in primary.merged_identities.items() if v}


def _contact_keys(contact: Contact) -> set[tuple[str, str]]:
    """Identity keys of a contact used to detect duplicates: (field, normalised value) for email and instagram."""
    keys: set[tuple[str, str]] = set()
    if contact.email.strip():
        keys.add(("email", contact.email.strip().lower()))
    if contact.instagram.strip():
        keys.add(("instagram", contact.instagram.strip().lstrip("@").lower()))
    digits = "".join(ch for ch in contact.phone if ch.isdigit())
    if len(digits) >= PHONE_MATCH_MIN_DIGITS:
        keys.add(("phone", digits))
    handle = re.sub(r"^(https?://)?(www\.)?(t\.me|telegram\.me)/", "", contact.telegram.strip(), flags=re.I)
    handle = handle.strip("/").lstrip("@").lower()
    if handle:
        keys.add(("telegram", handle))
    return keys


def _normal(field: str, value: str) -> str:
    """Normalise a contact field value for comparison."""
    value = value.strip().lower()
    if field == "phone":
        return "".join(ch for ch in value if ch.isdigit())
    if field == "telegram":
        return re.sub(r"^(https?://)?(www\.)?(t\.me|telegram\.me)/", "", value).strip("/").lstrip("@")
    if field == "instagram":
        return value.lstrip("@")
    return value


def _contacts_conflict(kept: Contact, other: Contact) -> bool:
    """True when both contacts have a non-empty value for a field and the normalised values differ."""
    for field in ("name", "role", "email", "phone", "telegram", "instagram", "website", "notes"):
        a, b = _normal(field, getattr(kept, field)), _normal(field, getattr(other, field))
        if a and b and a != b:
            return True
    return False


def _absorb_contact(kept: Contact, duplicate: Contact) -> None:
    """Fill blanks on ``kept`` from ``duplicate`` and repoint emails/drafts that referenced the duplicate."""
    changed = False
    for field in ("name", "role", "phone", "telegram", "website", "email", "instagram", "notes"):
        if not getattr(kept, field) and getattr(duplicate, field):
            setattr(kept, field, getattr(duplicate, field))
            changed = True
    if changed:
        kept.save()
    EmailSent.objects.filter(contact=duplicate).update(contact=kept)
    for draft in EmailDraft.objects.filter(contact=duplicate):
        draft.contact = kept
        draft.save(update_fields=["contact"])
    duplicate.delete()


def _move_contacts(primary: Lead, others: t.Sequence[Lead]) -> None:
    """Move contacts to the primary, merging ones with an identical email/instagram into the existing contact."""
    existing = list(primary.contacts.all())
    has_primary = any(c.is_primary for c in existing)
    for other in others:
        for contact in list(other.contacts.order_by("-is_primary", "pk")):
            keys = _contact_keys(contact)
            twin = next((c for c in existing if keys & _contact_keys(c)), None) if keys else None
            if twin is not None and not _contacts_conflict(twin, contact):
                _absorb_contact(twin, contact)
                continue
            if contact.is_primary and has_primary:
                contact.is_primary = False
            has_primary = has_primary or contact.is_primary
            contact.lead = primary
            contact.save()
            existing.append(contact)


def _move_related(primary: Lead, others: t.Sequence[Lead]) -> None:
    """Re-point actions, outreach messages, email drafts and sent emails at the primary."""
    ids = [o.pk for o in others]
    # save(update_fields=["lead"]) keeps updated_at and still writes a simple_history row for the move
    for model in (Action, OutreachMessage, EmailDraft):
        for obj in model.objects.filter(lead_id__in=ids):
            obj.lead = primary
            obj.save(update_fields=["lead"])
    EmailSent.objects.filter(lead_id__in=ids).update(lead=primary)


def _cleanup_review_tags(primary: Lead) -> None:
    """Drop review:duplicate-<n> tags nobody else carries any more, then review:duplicates if no group is left."""
    for tag in primary.tags.all():
        name = tag.name.lower()
        if name.startswith(REVIEW_GROUP_PREFIX) and not Lead.objects.filter(tags=tag).exclude(pk=primary.pk).exists():
            primary.tags.remove(tag)
    if not primary.tags.filter(name__istartswith=REVIEW_GROUP_PREFIX).exists():
        primary.tags.remove(*primary.tags.filter(name__iexact=REVIEW_GENERIC_TAG))


def _change_reason(others: t.Sequence[Lead], user: AbstractBaseUser | AnonymousUser | None) -> str:
    who = user.get_username() if user is not None and user.is_authenticated else "API"
    reason = f"merged {', '.join(f'#{o.pk}' for o in others)} by {who}"
    return reason if len(reason) <= CHANGE_REASON_MAX else reason[: CHANGE_REASON_MAX - 3] + "..."


def merge_leads(primary: Lead, others: t.Sequence[Lead], user: AbstractBaseUser | AnonymousUser | None = None) -> Lead:
    """Merge duplicate leads into ``primary`` in one transaction, then delete the others.

    Blank primary fields are filled from the others (oldest first), nothing non-empty is overwritten, notes are
    appended, tags and ticketing platforms are unioned, value/last_contact/temperature take the highest, status the
    most advanced. Contacts (de-duplicated by email/instagram), actions, DMs, drafts and sent emails move to the
    primary; a do-not-contact lead anywhere makes the primary do-not-contact and cascades suppression.

    Raises:
        MergeError: when ``others`` is empty, contains the primary, or more than ``MERGE_MAX_LEADS`` leads are given.
    """
    other_ids = list(dict.fromkeys(o.pk for o in others))
    if not other_ids:
        raise MergeError("Select at least one other lead to merge into the primary")
    if primary.pk in other_ids:
        raise MergeError("A lead cannot be merged into itself")
    if len(other_ids) + 1 > MERGE_MAX_LEADS:
        raise MergeError(f"Merge at most {MERGE_MAX_LEADS} leads at once")

    with transaction.atomic():
        locked = {lead.pk: lead for lead in Lead.objects.select_for_update().filter(pk__in=[primary.pk, *other_ids])}
        if len(locked) != len(other_ids) + 1:
            raise MergeError("Some of the leads no longer exist")
        locked_primary = locked[primary.pk]
        locked_others = sorted((locked[pk] for pk in other_ids), key=lambda lead: (lead.created_at, lead.pk))

        tag_ids = list(Tag.objects.filter(leads__in=locked_others).values_list("pk", flat=True))
        _merge_external_ref(locked_primary, locked_others)
        _merge_lead_fields(locked_primary, locked_others)
        _merge_do_not_contact(locked_primary, locked_others)
        locked_primary.tags.add(*tag_ids)

        _move_contacts(locked_primary, locked_others)
        _move_related(locked_primary, locked_others)
        _preserve_identities(locked_primary, locked_others)

        locked_primary._change_reason = _change_reason(locked_others, user)  # type: ignore[attr-defined]
        for other in locked_others:
            other.delete()
        locked_primary.save()
        suppress_outreach(locked_primary)
        _cleanup_review_tags(locked_primary)
    return locked_primary


def summarize_merge(leads: t.Sequence[Lead]) -> dict[int, dict[str, int]]:
    """Per lead id, how many contacts/actions/messages/drafts/emails it carries (what would move if merged away)."""
    return {
        lead.pk: {
            "contacts": lead.contacts.count(),
            "actions": lead.actions.count(),
            "messages": lead.messages.count(),
            "drafts": lead.email_drafts.count(),
            "emails": lead.emails_sent.count(),
        }
        for lead in leads
    }


# --- "Already contacted" rules and token-authenticated draft sending ---


def already_contacted_reasons(lead: Lead) -> list[str]:
    """Why this lead must be treated as already contacted (empty list when it has not been).

    Rules: any non-failed EmailSent; any OutreachMessage with status sent; lead status beyond new/qualified;
    a last_contact date. Used by both the email-draft send gate and the DM contact check.
    """
    reasons: list[str] = []
    if lead.emails_sent.exclude(status=EmailSent.Status.FAILED).exists():
        reasons.append("an email was already sent to this lead")
    if lead.messages.filter(status=OutreachMessage.Status.SENT).exists():
        reasons.append("a DM was already sent to this lead")
    if lead.status not in (Lead.Status.NEW, Lead.Status.QUALIFIED):
        reasons.append(f"lead status is '{lead.status}'")
    if lead.last_contact is not None:
        reasons.append(f"lead was last contacted on {lead.last_contact.isoformat()}")
    return reasons


def sends_today(user: User) -> int:
    """Emails this user has sent or has in flight (pending) since local midnight."""
    start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    return EmailSent.objects.filter(
        sent_by=user, status__in=[EmailSent.Status.PENDING, EmailSent.Status.SENT], created_at__gte=start
    ).count()


def draft_send_refusals(draft: EmailDraft, user: User) -> list[str]:
    """Reasons ``draft`` may not be sent by ``user`` through the token API (empty list when it may)."""
    if draft.assigned_to_id != user.pk:
        return ["draft is not assigned to you"]
    reasons: list[str] = []
    lead = draft.lead
    if lead.do_not_contact:
        reasons.append("lead is marked do not contact")
    reasons.extend(already_contacted_reasons(lead))
    if not draft.is_humanized:
        reasons.append("draft is not humanized (humanized_hash missing or does not match subject + body)")
    if _get_gmail_connection(user) is None:
        reasons.append("you have no active Gmail connection")
    if not draft.to:
        reasons.append("draft has no recipients")
    placeholders = validate_no_placeholders(draft.subject, draft.body)
    if placeholders:
        reasons.append(f"unreplaced placeholders: {', '.join(placeholders)}")
    return reasons


def is_stale_pending(email_sent: EmailSent) -> bool:
    """A PENDING send older than STALE_PENDING_MINUTES: the outcome is unknown (check Gmail's Sent folder).

    It still blocks resending to the lead until someone resolves it.
    """
    age = timezone.now() - email_sent.created_at
    return email_sent.status == EmailSent.Status.PENDING and age > timedelta(minutes=STALE_PENDING_MINUTES)


@dataclasses.dataclass
class DraftSendResult:
    """Outcome of one draft in a token-authenticated send."""

    draft_id: int
    sent: bool = False
    email_sent_id: int | None = None
    reasons: list[str] = dataclasses.field(default_factory=list)


def finalize_sent(email_sent: EmailSent, draft_id: int | None = None) -> None:
    """Commit a successful send: mark SENT, drop the matching draft(s), apply the lead updates and follow-up.

    Also used by the admin to resolve a stale PENDING row confirmed in Gmail.
    """
    with transaction.atomic():
        email_sent.status = EmailSent.Status.SENT
        email_sent.sent_at = email_sent.sent_at or timezone.now()
        email_sent.error_message = ""
        email_sent.save(update_fields=["status", "sent_at", "error_message"])
        same_content = Q(lead_id=email_sent.lead_id, subject=email_sent.subject, to=email_sent.to)
        EmailDraft.objects.filter(Q(pk=draft_id) | same_content if draft_id else same_content).delete()
        _apply_sent_effects(Lead.objects.select_for_update().get(pk=email_sent.lead_id), email_sent)


def mark_send_failed(email_sent: EmailSent, reason: str) -> None:
    """Resolve a PENDING send as not delivered (a FAILED row never blocks a retry)."""
    email_sent.status = EmailSent.Status.FAILED
    email_sent.error_message = reason
    email_sent.save(update_fields=["status", "error_message"])


def _reserve_send(draft_id: int, user: User, result: DraftSendResult) -> tuple[EmailDraft, EmailSent] | None:
    """Phase A (short transaction): re-check every rule under locks and record a PENDING EmailSent.

    Locks the user's GmailConnection (serialises their daily-limit check) and the lead. The PENDING row counts as
    "already contacted" and towards the daily limit, so a retry or concurrent send is refused until it resolves.
    """
    with transaction.atomic():
        connection = GmailConnection.objects.select_for_update().filter(user=user).first()
        draft = EmailDraft.objects.select_related("lead", "assigned_to").filter(pk=draft_id).first()
        if draft is None:
            result.reasons.append("draft not found")
            return None
        draft.lead = Lead.objects.select_for_update().get(pk=draft.lead_id)
        reasons = draft_send_refusals(draft, user)
        if connection is not None and sends_today(user) >= int(settings.EMAIL_SEND_DAILY_LIMIT_PER_USER):
            reasons.append(f"daily send limit reached ({settings.EMAIL_SEND_DAILY_LIMIT_PER_USER} per user per day)")
        if reasons:
            result.reasons = reasons
            return None
        email_sent = EmailSent.objects.create(
            lead=draft.lead,
            contact=draft.contact,
            template=draft.template,
            from_email=_resolve_from_email(_get_gmail_connection(user)),
            to=draft.to,
            bcc=draft.bcc or [],
            subject=draft.subject,
            body=append_signature(draft.body, user),
            status=EmailSent.Status.PENDING,
            sent_by=user,
        )
        return draft, email_sent


def send_draft_as_user(draft_id: int, user: User) -> DraftSendResult:
    """Send one assigned draft as ``user`` (their Gmail, their signature) if every safety rule passes.

    Three steps so a Gmail call never runs inside a transaction and a retry can never double-send:
    (A) reserve: re-check the rules under locks and commit a PENDING EmailSent; (B) call Gmail with no
    transaction open; (C) commit the outcome: SENT plus lead updates, follow-up action and draft deletion, or
    FAILED with the error (the draft stays and a FAILED row does not block a retry). If the process dies
    between B and C the row stays PENDING, which keeps blocking resends until someone checks Gmail's Sent folder.
    """
    from leads.gmail import get_gmail_credentials, send_email_via_gmail

    result = DraftSendResult(draft_id=draft_id)
    reserved = _reserve_send(draft_id, user, result)
    if reserved is None:
        return result
    draft, email_sent = reserved

    try:
        connection = _get_gmail_connection(user)
        if connection is None:
            raise ValueError("Gmail account not connected")
        credentials = get_gmail_credentials(connection)
        send_email_via_gmail(
            credentials,
            email_sent.from_email,
            email_sent.to,
            email_sent.subject,
            email_sent.body,
            email_sent.bcc or None,
        )
    except Exception as e:  # noqa: BLE001 - reported to the caller
        logger.warning("Token send of draft %s failed: %s", draft_id, e)
        mark_send_failed(email_sent, str(e))
        result.reasons.append(f"send failed: {e}")
        return result

    result.email_sent_id = email_sent.pk
    result.sent = True  # Gmail accepted it; from here on never call Gmail again for this draft
    try:
        email_sent.sent_at = timezone.now()
        finalize_sent(email_sent, draft_id=draft.pk)
    except Exception:
        logger.exception("Bookkeeping failed after Gmail accepted email #%s (draft %s)", email_sent.pk, draft_id)
        result.reasons.append("sent; bookkeeping failed, check admin (email stays pending until resolved)")
    return result


def send_drafts_as_user(draft_ids: list[int], user: User) -> list[DraftSendResult]:
    """Send several drafts as ``user``; each is judged independently (order preserved, duplicates collapsed)."""
    return [send_draft_as_user(draft_id, user) for draft_id in dict.fromkeys(draft_ids)]

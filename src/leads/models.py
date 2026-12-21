import hashlib
import secrets
import typing as t
from urllib.parse import parse_qs, quote, urlparse

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F
from django.utils import timezone
from encrypted_fields.fields import EncryptedTextField
from simple_history.models import HistoricalRecords
from solo.models import SingletonModel


class City(models.Model):
    """City model for lead location."""

    name = models.CharField(max_length=255)
    country = models.CharField(max_length=255)
    iso2 = models.CharField(max_length=2)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "cities"
        constraints = [
            models.UniqueConstraint(fields=["name", "iso2"], name="leads_city_unique_name_country"),
        ]
        indexes = [
            models.Index(fields=["name"], name="leads_city_name"),
            models.Index(fields=["country"], name="leads_city_country"),
        ]

    def __str__(self) -> str:
        """Return string representation."""
        return f"{self.name}, {self.country}"


class LeadType(models.Model):
    """Lead type model."""

    name = models.CharField(max_length=100, unique=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        """Return string representation."""
        return self.name


class Tag(models.Model):
    """Tag model for lead categorization."""

    name = models.CharField(max_length=100, unique=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        """Return string representation."""
        return self.name


class Lead(models.Model):
    """Lead model for CRM."""

    class Status(models.TextChoices):
        NEW = "new", "New"
        CONTACTED = "contacted", "Contacted"
        REPLIED = "replied", "Replied"
        QUALIFIED = "qualified", "Qualified"
        CALL_BOOKED = "call_booked", "Call booked"
        DEMO_DONE = "demo_done", "Demo done"
        ORG_CREATED = "org_created", "Org created"
        FIRST_EVENT_LIVE = "first_event_live", "First event live"
        CONVERTED = "converted", "Converted"
        LOST = "lost", "Lost"

    class Temperature(models.TextChoices):
        COLD = "cold", "Cold"
        WARM = "warm", "Warm"
        HOT = "hot", "Hot"

    # Basic info
    name = models.CharField(max_length=255)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=50, blank=True)

    # Organization
    company = models.CharField(max_length=255, blank=True)
    lead_type = models.ForeignKey(LeadType, on_delete=models.SET_NULL, null=True, blank=True, related_name="leads")

    # Location
    city = models.ForeignKey(City, on_delete=models.SET_NULL, null=True, blank=True, related_name="leads")

    # Social & web
    telegram = models.CharField(max_length=255, blank=True, help_text="Telegram username or link")
    instagram = models.CharField(max_length=255, blank=True, help_text="Instagram handle")
    website = models.URLField(blank=True)
    bluesky = models.CharField(max_length=255, blank=True, help_text="Bluesky handle or profile URL")
    facebook = models.CharField(max_length=255, blank=True, help_text="Facebook page URL or slug")
    linkedin = models.CharField(max_length=255, blank=True, help_text="LinkedIn profile/company URL")
    whatsapp = models.CharField(max_length=50, blank=True, help_text="WhatsApp number (international format)")
    ticketing_platforms = models.JSONField(
        default=list, blank=True, help_text="Ticketing platform keys they use (e.g. eventbrite, ra)"
    )
    external_ref = models.CharField(
        max_length=255, blank=True, help_text="Stable ID from an external tool, used for idempotent upserts"
    )

    # Identities of leads merged into this one, so re-imports of them resolve here (see service.merge_leads)
    merged_external_refs = models.JSONField(
        default=list, blank=True, editable=False, help_text="external_refs of leads merged into this one"
    )
    merged_identities = models.JSONField(
        default=dict,
        blank=True,
        editable=False,
        help_text="Handles of merged leads, {field: [values]} for bluesky/facebook/linkedin/whatsapp",
    )

    # Suppression: set only by explicit action, never cleared by upsert/import/research
    do_not_contact = models.BooleanField(default=False, help_text="Never message this lead (suppressed forever)")
    do_not_contact_reason = models.TextField(blank=True)
    do_not_contact_at = models.DateTimeField(null=True, blank=True)

    # Lead tracking
    source = models.CharField(max_length=255, blank=True, help_text="How they found us / we found them")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.NEW)
    temperature = models.CharField(max_length=10, choices=Temperature.choices, default=Temperature.COLD)
    tags = models.ManyToManyField(Tag, blank=True, related_name="leads")

    # Follow-up
    last_contact = models.DateField(null=True, blank=True)

    # Notes & value
    notes = models.TextField(blank=True)
    value = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True, help_text="Estimated deal value"
    )

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    history = HistoricalRecords()

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            # Choice fields and dates - frequently filtered
            models.Index(fields=["status"], name="leads_lead_status"),
            models.Index(fields=["do_not_contact"], name="leads_lead_dnc"),
            models.Index(fields=["temperature"], name="leads_lead_temperature"),
            models.Index(fields=["created_at"], name="leads_lead_created_at"),
            # Contact fields - frequently searched/filtered (Note: FKs like city/lead_type get auto-indexed)
            models.Index(fields=["email"], name="leads_lead_email"),
            models.Index(fields=["phone"], name="leads_lead_phone"),
            models.Index(fields=["instagram"], name="leads_lead_instagram"),
            models.Index(fields=["telegram"], name="leads_lead_telegram"),
            models.Index(fields=["website"], name="leads_lead_website"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["external_ref"],
                condition=~models.Q(external_ref=""),
                name="leads_lead_unique_external_ref",
            ),
        ]

    def clean(self) -> None:
        """Normalise external_ref before uniqueness validation so e.g. "ABC" vs "abc" is a form error."""
        self.external_ref = self.external_ref.strip().lower()

    def save(self, *args: t.Any, **kwargs: t.Any) -> None:
        """Normalise external_ref (strip + lowercase) so matching and the unique constraint are exact."""
        self.external_ref = self.external_ref.strip().lower()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        """Return string representation."""
        return self.name


class Contact(models.Model):
    """Contact model: a person/endpoint attached to a Lead."""

    lead = models.ForeignKey(Lead, on_delete=models.CASCADE, related_name="contacts")
    name = models.CharField(max_length=255, help_text="Person name or label (e.g., 'Primary', 'Booker')")
    role = models.CharField(max_length=100, blank=True, help_text="Role at the organization (e.g., 'booker')")

    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=50, blank=True)
    telegram = models.CharField(max_length=255, blank=True, help_text="Telegram username or link")
    instagram = models.CharField(max_length=255, blank=True, help_text="Instagram handle")
    website = models.URLField(blank=True)

    notes = models.TextField(blank=True)
    is_primary = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    history = HistoricalRecords()

    class Meta:
        ordering = ["-is_primary", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["lead"],
                condition=models.Q(is_primary=True),
                name="leads_contact_unique_primary_per_lead",
            ),
        ]
        indexes = [
            models.Index(fields=["email"], name="leads_contact_email"),
            models.Index(fields=["phone"], name="leads_contact_phone"),
            models.Index(fields=["instagram"], name="leads_contact_instagram"),
            models.Index(fields=["telegram"], name="leads_contact_telegram"),
            models.Index(fields=["website"], name="leads_contact_website"),
        ]

    def __str__(self) -> str:
        """Return string representation."""
        return f"{self.name} ({self.lead.name})"


class Action(models.Model):
    """Action model for lead follow-up tasks."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        IN_PROGRESS = "in_progress", "In Progress"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"

    lead = models.ForeignKey(Lead, on_delete=models.CASCADE, related_name="actions")
    name = models.CharField(max_length=255)
    notes = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    due_date = models.DateField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    history = HistoricalRecords()

    class Meta:
        ordering = [F("due_date").asc(nulls_last=True), "created_at"]
        indexes = [
            models.Index(fields=["status"], name="leads_action_status"),
            models.Index(fields=["due_date"], name="leads_action_due_date"),
            models.Index(fields=["created_at"], name="leads_action_created_at"),
        ]

    def __str__(self) -> str:
        """Return string representation."""
        return f"{self.name} ({self.lead.name})"


def _hash_matches(text: str, expected: str) -> bool:
    """True when sha256(text) equals a non-empty expected hash."""
    return bool(expected) and hashlib.sha256(text.encode()).hexdigest() == expected


def _refuse_do_not_contact(obj: "EmailDraft | OutreachMessage") -> None:
    """Raise ValidationError when creating an object for a do-not-contact lead."""
    if obj._state.adding and obj.lead_id and obj.lead.do_not_contact:
        raise ValidationError(f"{obj.lead.name} is marked do not contact")


def _extract_handle(value: str, hosts: tuple[str, ...]) -> str:
    """Return the bare handle from a handle, @handle or profile URL on one of ``hosts``."""
    value = value.strip()
    if "/" in value or any(host in value.lower() for host in hosts):
        parsed = urlparse(value if "//" in value else f"//{value}")
        segments = [seg for seg in parsed.path.split("/") if seg]
        if segments and segments[0].lower() in ("profile", "u", "_u"):
            segments = segments[1:]
        value = segments[0] if segments else ""
    return value.lstrip("@").strip()


def _facebook_slug(value: str) -> str:
    """Return the page slug/ID from a Facebook URL or bare slug."""
    value = value.strip()
    if "/" not in value and "facebook.com" not in value.lower() and "fb.com" not in value.lower():
        return value.lstrip("@")
    parsed = urlparse(value if "//" in value else f"//{value}")
    segments = [seg for seg in parsed.path.split("/") if seg]
    if segments and segments[0].lower() == "profile.php":
        return parse_qs(parsed.query).get("id", [""])[0]
    if segments and segments[0].lower() == "pages":
        return segments[-1]
    return segments[0] if segments else ""


def _linkedin_url(value: str) -> str:
    """Return a safe https LinkedIn URL, or "" unless the host is linkedin.com / www.linkedin.com."""
    value = value.strip()
    if not value:
        return ""
    try:
        parsed = urlparse(value if "://" in value else f"https://{value}")
        host = (parsed.hostname or "").lower()
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or host not in ("linkedin.com", "www.linkedin.com"):
        return ""
    return f"https://{host}{quote(parsed.path, safe='/%-._~')}"


class OutreachMessage(models.Model):
    """A prepared direct message to send by hand to a lead on a social channel."""

    class Channel(models.TextChoices):
        INSTAGRAM = "instagram", "Instagram"
        FACEBOOK = "facebook", "Facebook"
        WHATSAPP = "whatsapp", "WhatsApp"
        BLUESKY = "bluesky", "Bluesky"
        LINKEDIN = "linkedin", "LinkedIn"
        TELEGRAM = "telegram", "Telegram"

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SENT = "sent", "Sent"
        SKIPPED = "skipped", "Skipped"

    lead = models.ForeignKey(Lead, on_delete=models.CASCADE, related_name="messages")
    channel = models.CharField(max_length=20, choices=Channel.choices)
    text = models.TextField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    assigned_to = models.ForeignKey(
        "auth.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_outreach_messages",
        help_text="Who is expected to send this message",
    )
    sent_at = models.DateTimeField(null=True, blank=True)
    sent_by = models.ForeignKey(
        "auth.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sent_outreach_messages",
    )
    humanized_hash = models.CharField(max_length=255, blank=True, help_text="Hash of the humanized text (audit)")
    batch = models.CharField(max_length=255, blank=True, help_text="Batch label from the producing tool")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    history = HistoricalRecords()

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status"], name="leads_outreach_status"),
            models.Index(fields=["channel"], name="leads_outreach_channel"),
            models.Index(fields=["batch"], name="leads_outreach_batch"),
            models.Index(fields=["created_at"], name="leads_outreach_created_at"),
        ]

    @property
    def is_humanized(self) -> bool:
        """True when the text still matches the hash recorded when it was humanized."""
        return _hash_matches(self.text, self.humanized_hash)

    def clean(self) -> None:
        """Refuse new messages for do-not-contact leads."""
        _refuse_do_not_contact(self)

    def __str__(self) -> str:
        """Return string representation."""
        return f"{self.get_channel_display()} DM to {self.lead.name} ({self.status})"

    def _lead_handle(self, field: str) -> str:
        """Return the lead's value for ``field``, falling back to a contact that has it."""
        value: str = getattr(self.lead, field, "") or ""
        if value:
            return value
        for contact in sorted(self.lead.contacts.all(), key=lambda c: not c.is_primary):
            if getattr(contact, field, ""):
                return str(getattr(contact, field))
        return ""

    @property
    def deeplink(self) -> str:
        """Return the URL that opens a DM to the lead on this channel, or "" if the lead lacks the field."""
        channel = self.Channel
        if self.channel == channel.INSTAGRAM:
            handle = _extract_handle(self._lead_handle("instagram"), ("instagram.com", "ig.me"))
            return f"https://ig.me/m/{quote(handle, safe='._')}" if handle else ""
        if self.channel == channel.FACEBOOK:
            slug = _facebook_slug(self.lead.facebook)
            return f"https://m.me/{quote(slug, safe='.-_')}" if slug else ""
        if self.channel == channel.WHATSAPP:
            digits = "".join(ch for ch in self.lead.whatsapp if ch.isdigit())
            if not digits:
                return ""
            return f"https://wa.me/{digits}?text={quote(self.text, safe='')}"
        if self.channel == channel.BLUESKY:
            handle = _extract_handle(self.lead.bluesky, ("bsky.app",))
            return f"https://bsky.app/profile/{quote(handle, safe='.-_:')}" if handle else ""
        if self.channel == channel.LINKEDIN:
            return _linkedin_url(self.lead.linkedin)
        if self.channel == channel.TELEGRAM:
            handle = _extract_handle(self._lead_handle("telegram"), ("t.me", "telegram.me"))
            return f"https://t.me/{quote(handle, safe='._')}" if handle else ""
        return ""


class ResearchPromptConfig(SingletonModel):
    """Singleton config for research prompt template."""

    prompt_template = models.TextField(
        default="Research leads in {city} for event promotion.\n\nLead types: {lead_types}\n\nOutput schema: {schema}",
        help_text="Use {city}, {lead_types}, and {schema} as placeholders. See PROMPT_TEMPLATE.md for full template.",
    )

    class Meta:
        verbose_name = "Research Prompt Config"

    def __str__(self) -> str:
        return "Research Prompt Config"


class ResearchJob(models.Model):
    """Track Gemini deep research jobs."""

    class Status(models.TextChoices):
        NOT_STARTED = "not_started", "Not Started"
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"

    city = models.ForeignKey(City, on_delete=models.CASCADE, related_name="research_jobs")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.NOT_STARTED)
    gemini_interaction_id = models.CharField(max_length=255, blank=True)
    raw_result = models.TextField(blank=True, null=True)
    result = models.JSONField(null=True, blank=True)
    error = models.TextField(blank=True)
    leads_created = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["city"],
                condition=models.Q(status__in=["pending", "running"]),
                name="unique_active_research_per_city",
            ),
        ]

    def __str__(self) -> str:
        return f"Research: {self.city} ({self.status})"


class EmailTemplate(models.Model):
    """Reusable email template with placeholder support."""

    class Language(models.TextChoices):
        EN = "en", "English"
        IT = "it", "Italian"
        ES = "es", "Spanish"
        DE = "de", "German"
        FR = "fr", "French"

    name = models.CharField(max_length=255, unique=True, help_text="Template identifier (e.g., 'Initial Outreach')")
    language = models.CharField(
        max_length=5, choices=Language.choices, default=Language.EN, help_text="Language of the template"
    )
    subject = models.CharField(max_length=255, help_text="Subject line. Use {lead.name}, {lead.city}, etc.")
    body = models.TextField(help_text="Email body. Use {lead.name}, {lead.city}, etc.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    history = HistoricalRecords()

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        """Return string representation."""
        return f"{self.name} ({self.get_language_display()})"


class EmailSent(models.Model):
    """Record of an email sent to a lead."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    lead = models.ForeignKey(Lead, on_delete=models.CASCADE, related_name="emails_sent")
    contact = models.ForeignKey(
        "Contact",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="emails_sent",
        help_text="Contact this email was addressed to (if known)",
    )
    template = models.ForeignKey(
        EmailTemplate, on_delete=models.SET_NULL, null=True, blank=True, related_name="emails_sent"
    )
    from_email = models.EmailField(help_text="Sender email address")
    to = models.JSONField(help_text="List of recipient email addresses")
    bcc = models.JSONField(default=list, blank=True, help_text="List of BCC email addresses")
    subject = models.CharField(max_length=255, help_text="Rendered subject at send time")
    body = models.TextField(help_text="Rendered body at send time")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    sent_by = models.ForeignKey(
        "auth.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="emails_sent_by_user",
        help_text="User who initiated the send",
    )
    error_message = models.TextField(blank=True, help_text="Error details if sending failed")
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Email Sent"
        verbose_name_plural = "Emails Sent"
        indexes = [
            models.Index(fields=["status"], name="leads_emailsent_status"),
            models.Index(fields=["sent_at"], name="leads_emailsent_sent_at"),
            models.Index(fields=["created_at"], name="leads_emailsent_created_at"),
        ]

    def __str__(self) -> str:
        """Return string representation."""
        return f"Email to {self.lead.name}: {self.subject[:50]}"


class EmailDraft(models.Model):
    """Draft email to be sent to a lead."""

    lead = models.ForeignKey(
        Lead,
        on_delete=models.CASCADE,
        related_name="email_drafts",
    )
    contact = models.ForeignKey(
        "Contact",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="email_drafts",
        help_text="Contact this draft is addressed to (if known)",
    )
    template = models.ForeignKey(
        EmailTemplate,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="email_drafts",
    )
    from_email = models.CharField(
        blank=True, help_text="Sender email address (defaults to DEFAULT_FROM_EMAIL)", max_length=255
    )
    assigned_to = models.ForeignKey(
        "auth.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_email_drafts",
        help_text="User whose queue this draft belongs to (sends from their Gmail)",
    )
    to = models.JSONField(default=list, help_text="List of recipient email addresses")
    bcc = models.JSONField(default=list, blank=True, help_text="List of BCC email addresses")
    subject = models.CharField(max_length=255, help_text="Email subject")
    body = models.TextField(help_text="Email body")
    humanized_hash = models.CharField(
        max_length=255, blank=True, help_text="sha256 of subject + \\x1f + body as humanized (audit)"
    )
    batch = models.CharField(max_length=255, blank=True, help_text="Batch label from the producing tool")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    history = HistoricalRecords()

    class Meta:
        ordering = ["-updated_at"]
        verbose_name = "Email Draft"
        verbose_name_plural = "Email Drafts"
        indexes = [
            models.Index(fields=["created_at"], name="leads_emaildraft_created"),
            models.Index(fields=["updated_at"], name="leads_emaildraft_updated"),
        ]

    @property
    def is_humanized(self) -> bool:
        """True when subject + body still match the hash recorded when they were humanized."""
        return _hash_matches(f"{self.subject}\x1f{self.body}", self.humanized_hash)

    def clean(self) -> None:
        """Refuse new drafts for do-not-contact leads."""
        _refuse_do_not_contact(self)

    def __str__(self) -> str:
        """Return string representation."""
        subject_preview = self.subject[:50] if self.subject else "(no subject)"
        return f"Draft: {subject_preview} -> {self.lead.name}"


class GmailConnection(models.Model):
    """Per-user Gmail OAuth2 connection for sending emails via Gmail API."""

    user = models.OneToOneField(
        "auth.User",
        on_delete=models.CASCADE,
        related_name="gmail_connection",
    )
    email = models.EmailField(help_text="The Gmail address connected")
    refresh_token = EncryptedTextField(help_text="OAuth2 refresh token (encrypted at rest)")
    is_active = models.BooleanField(default=True, help_text="Set to False on auth errors")
    connected_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Gmail Connection"
        verbose_name_plural = "Gmail Connections"

    def __str__(self) -> str:
        """Return string representation."""
        status = "active" if self.is_active else "disconnected"
        return f"{self.email} ({status})"


class EmailSignature(models.Model):
    """Per-user HTML email signature, auto-appended to outgoing emails."""

    user = models.OneToOneField(
        "auth.User",
        on_delete=models.CASCADE,
        related_name="email_signature",
    )
    body = models.TextField(
        blank=True,
        default="",
        help_text="HTML signature content. Appended to all outgoing emails.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Email Signature"
        verbose_name_plural = "Email Signatures"

    def __str__(self) -> str:
        """Return string representation."""
        return f"Signature for {self.user.get_full_name() or self.user.username}"


class UserApiToken(models.Model):
    """Personal API token that authenticates API requests as one user (``Authorization: Bearer <token>``).

    Only the sha256 hash of the token is stored; the plaintext is shown once, at creation.
    """

    TOKEN_PREFIX = "mcrm_"

    user = models.ForeignKey("auth.User", on_delete=models.CASCADE, related_name="api_tokens")
    name = models.CharField(max_length=100, help_text="What this token is for (e.g. 'laptop CLI')")
    token_hash = models.CharField(max_length=64, unique=True, editable=False, help_text="sha256 hex of the token")
    prefix = models.CharField(max_length=12, editable=False, help_text="First characters of the token, to recognise it")
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "API Token"
        verbose_name_plural = "API Tokens"

    @staticmethod
    def hash_token(token: str) -> str:
        """Return the sha256 hex digest stored for a plaintext token."""
        return hashlib.sha256(token.encode()).hexdigest()

    @classmethod
    def issue(cls, user: t.Any, name: str) -> tuple["UserApiToken", str]:
        """Create a token for ``user``; returns ``(row, plaintext)``. The plaintext is never stored."""
        plaintext = f"{cls.TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
        row = cls.objects.create(
            user=user, name=name, token_hash=cls.hash_token(plaintext), prefix=plaintext[: len(cls.TOKEN_PREFIX) + 4]
        )
        return row, plaintext

    @property
    def is_active(self) -> bool:
        """True while the token has not been revoked."""
        return self.revoked_at is None

    def revoke(self) -> None:
        """Revoke the token (idempotent)."""
        if self.revoked_at is None:
            self.revoked_at = timezone.now()
            self.save(update_fields=["revoked_at"])

    def __str__(self) -> str:
        """Return string representation."""
        return f"{self.name} ({self.prefix}...)"

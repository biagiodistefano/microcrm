"""Tests for the follow-up lifecycle: sending closes the follow-up it answers and schedules the next one."""

import typing as t
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.utils import timezone

from leads import service
from leads.models import Action, EmailDraft, EmailSent, Lead, OutreachMessage

pytestmark = pytest.mark.django_db


def message(lead: Lead, status: str = "draft", channel: str = "instagram") -> OutreachMessage:
    return OutreachMessage.objects.create(lead=lead, channel=channel, text="hi", status=status)


def email(lead: Lead, status: str) -> EmailSent:
    return EmailSent.objects.create(lead=lead, from_email="a@b.c", to=["x@y.z"], subject="s", body="b", status=status)


def action(lead: Lead, name: str, notes: str = "", days: int | None = 0, **extra: t.Any) -> Action:
    due = None if days is None else timezone.localdate() + timedelta(days=days)
    return Action.objects.create(lead=lead, name=name, notes=notes, due_date=due, **extra)


def send_dm(lead: Lead) -> OutreachMessage:
    return service.mark_message_sent(message(lead), None)


def send_admin_email(lead: Lead) -> EmailSent:
    return service.send_email_to_lead(lead, "S", "<p>b</p>", ["org@example.com"])


def send_token_email(lead: Lead) -> None:
    service.finalize_sent(email(lead, "pending"))


SENDERS = [send_dm, send_admin_email, send_token_email]


def new_follow_ups(lead: Lead, before: set[int]) -> list[Action]:
    return list(Action.objects.filter(lead=lead).exclude(pk__in=before))


@pytest.mark.parametrize("send", SENDERS)
class TestClosing:
    @pytest.mark.parametrize(
        ("name", "notes"),
        [
            ("Follow up Instagram DM", "Follow up on outreach message #1"),
            ("Follow up WhatsApp DM", "Follow up on outreach message #2"),
            ("Follow up email", "Follow up on email #3"),
        ],
    )
    def test_auto_created_closes_even_when_due_in_future(
        self, lead: Lead, send: t.Callable[[Lead], object], name: str, notes: str
    ) -> None:
        old = action(lead, name, notes, days=30)
        send(lead)
        old.refresh_from_db()
        assert old.status == Action.Status.COMPLETED and old.completed_at is not None
        assert old.history.first().status == Action.Status.COMPLETED

    @pytest.mark.parametrize(
        ("name", "days", "status"),
        [
            ("Follow up with Anna", -3, "pending"),
            ("FOLLOW-UP on pricing", 0, "pending"),
            ("follow up call", -1, "in_progress"),
        ],
    )
    def test_hand_written_due_closes(
        self, lead: Lead, send: t.Callable[[Lead], object], name: str, days: int, status: str
    ) -> None:
        old = action(lead, name, days=days, status=status)
        send(lead)
        old.refresh_from_db()
        assert old.status == Action.Status.COMPLETED and old.completed_at is not None

    @pytest.mark.parametrize(
        ("name", "notes", "days"),
        [
            ("Follow up in January", "", 30),
            ("Follow up someday", "", None),
            ("Follow up email", "my own reminder", 30),
            ("Send proposal", "", -10),
            ("Call to follow up", "Follow up on email #1", -10),
        ],
    )
    def test_other_actions_stay_open(
        self, lead: Lead, send: t.Callable[[Lead], object], name: str, notes: str, days: int | None
    ) -> None:
        kept = action(lead, name, notes, days=days)
        send(lead)
        kept.refresh_from_db()
        assert kept.status == Action.Status.PENDING and kept.completed_at is None

    def test_cancelled_untouched(self, lead: Lead, send: t.Callable[[Lead], object]) -> None:
        old = action(lead, "Follow up email", "Follow up on email #1", status="cancelled")
        send(lead)
        old.refresh_from_db()
        assert old.status == Action.Status.CANCELLED and old.completed_at is None

    def test_other_leads_actions_untouched(self, lead: Lead, send: t.Callable[[Lead], object]) -> None:
        other = action(Lead.objects.create(name="Other"), "Follow up email", "Follow up on email #1", days=-1)
        send(lead)
        other.refresh_from_db()
        assert other.status == Action.Status.PENDING


class TestCadence:
    @pytest.mark.parametrize(
        ("earlier_dms", "earlier_emails", "days"),
        [(0, 0, 4), (1, 0, 7), (0, 1, 7), (1, 1, None), (2, 0, None), (0, 3, None)],
    )
    @pytest.mark.parametrize("send", SENDERS)
    def test_touch_count(
        self,
        lead: Lead,
        send: t.Callable[[Lead], object],
        earlier_dms: int,
        earlier_emails: int,
        days: int | None,
    ) -> None:
        for _ in range(earlier_dms):
            message(lead, status="sent")
        for _ in range(earlier_emails):
            email(lead, "sent")
        if earlier_dms or earlier_emails:
            Lead.objects.filter(pk=lead.pk).update(status="contacted")
        lead.refresh_from_db()
        send(lead)
        created = new_follow_ups(lead, set())
        expected = [] if days is None else [timezone.localdate() + timedelta(days=days)]
        assert [a.due_date for a in created] == expected

    def test_uncounted_rows(self, lead: Lead) -> None:
        email(lead, "failed")
        message(lead, status="skipped")
        message(lead, status="draft")
        other = Lead.objects.create(name="Other")
        message(other, status="sent")
        email(other, "sent")
        send_dm(lead)
        assert Action.objects.get(lead=lead).due_date == timezone.localdate() + timedelta(days=4)

    def test_sequence_leaves_no_stale_actions(self, lead: Lead) -> None:
        send_dm(lead)
        send_admin_email(lead)
        second = Action.objects.get(lead=lead, status="pending")
        assert second.name == "Follow up email"
        assert second.notes.startswith("Follow up on email #")
        assert second.due_date == timezone.localdate() + timedelta(days=7)
        send_dm(lead)
        assert not Action.objects.filter(lead=lead, status="pending").exists()
        assert Action.objects.filter(lead=lead, status="completed").count() == 2

    @pytest.mark.parametrize("status", ["replied", "call_booked", "demo_done", "org_created"])
    @pytest.mark.parametrize("send", SENDERS)
    def test_later_status_keeps_first_interval(self, lead: Lead, send: t.Callable[[Lead], object], status: str) -> None:
        for _ in range(3):
            message(lead, status="sent")
        Lead.objects.filter(pk=lead.pk).update(status=status)
        lead.refresh_from_db()
        send(lead)
        lead.refresh_from_db()
        assert lead.status == status
        assert Action.objects.get(lead=lead).due_date == timezone.localdate() + timedelta(days=4)


class TestAdminSendPath:
    @pytest.mark.parametrize("status", ["new", "qualified"])
    def test_draft_send_moves_to_contacted_with_one_follow_up(self, lead: Lead, status: str) -> None:
        Lead.objects.filter(pk=lead.pk).update(status=status)
        draft = EmailDraft.objects.create(lead=lead, subject="S", body="B", to=["x@y.z"])
        sent = service.send_email_draft(draft)
        # the caller's in-memory lead is consistent, so a later save cannot undo the update
        assert sent.lead.status == Lead.Status.CONTACTED and sent.lead.last_contact == timezone.localdate()
        sent.lead.save()
        lead.refresh_from_db()
        assert lead.status == Lead.Status.CONTACTED and lead.last_contact == timezone.localdate()
        follow_up = Action.objects.get(lead=lead)
        assert (follow_up.name, follow_up.notes) == ("Follow up email", f"Follow up on email #{sent.pk}")

    @patch("leads.service.EmailMessage")
    def test_failed_send_changes_nothing(self, email_class: MagicMock, lead: Lead) -> None:
        email_class.return_value.send.side_effect = Exception("SMTP error")
        old = action(lead, "Follow up email", "Follow up on email #1", days=-1)
        with pytest.raises(Exception, match="SMTP error"):
            send_admin_email(lead)
        lead.refresh_from_db()
        old.refresh_from_db()
        assert lead.status == Lead.Status.NEW and lead.last_contact is None
        assert old.status == Action.Status.PENDING
        assert Action.objects.count() == 1

    def test_bookkeeping_error_never_marks_delivered_email_failed(self, lead: Lead) -> None:
        with patch("leads.service._record_touch", side_effect=RuntimeError("boom")):
            sent = send_admin_email(lead)
        sent.refresh_from_db()
        assert sent.status == EmailSent.Status.SENT and sent.error_message == ""


def test_already_sent_message_is_idempotent(lead: Lead) -> None:
    sent = send_dm(lead)
    before = list(Action.objects.values_list("pk", "status", "due_date"))
    service.mark_message_sent(sent, None)
    assert list(Action.objects.values_list("pk", "status", "due_date")) == before
    assert len(before) == 1

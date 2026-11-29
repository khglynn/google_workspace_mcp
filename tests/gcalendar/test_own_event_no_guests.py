"""
fork-local tests for the fork-local update_event_no_guests and
delete_event_no_guests tools (2026-11-29).

Their promise: they change or delete only an event that is the account's alone
(no guests, the account its organizer and creator), checked against the event as
Google holds it right before the write, the write conditional on that read's
ETag, and nobody ever notified. These tests hold each part of that, the shape
(no parameter that reaches another person), and the NAME lines in
core/tool_tiers.yaml an upstream sync could drop.
"""

import inspect
import os
import sys

import httplib2
import pytest
from googleapiclient.errors import HttpError

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from core.tool_tier_loader import get_tools_for_tier
from core.utils import UserInputError
from gcalendar import calendar_tools

ME = "me@example.com"
TOOLS = ("update_event_no_guests", "delete_event_no_guests")


def _unwrap(tool):
    """Unwrap FunctionTool + decorators to the original async function."""
    fn = tool.fn if hasattr(tool, "fn") else tool
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


update = _unwrap(calendar_tools.update_event_no_guests)
delete = _unwrap(calendar_tools.delete_event_no_guests)


def _own_event(**overrides):
    event = {
        "id": "evt1",
        "etag": '"etag-1"',
        "status": "confirmed",
        "eventType": "default",
        "summary": "Made-up visit",
        "htmlLink": "https://calendar.example/event",
        "start": {"dateTime": "2030-01-02T15:00:00-06:00"},
        "end": {"dateTime": "2030-01-02T16:00:00-06:00"},
        "organizer": {"email": ME, "self": True},
        "creator": {"email": ME, "self": True},
    }
    event.update(overrides)
    return event


def _http_error(status):
    return HttpError(httplib2.Response({"status": status}), b"{}")


class _Request:
    def __init__(self, log, name, result=None, error=None):
        self.headers = {}
        self._log, self._name, self._result, self._error = log, name, result, error

    def execute(self):
        self._log.append((self._name, dict(self.headers)))
        if self._error:
            raise self._error
        return self._result


class _Events:
    """events() of a fake Calendar service that records every call, in order."""

    def __init__(self, event=None, get_error=None, write_error=None):
        self.log = []
        self.kwargs = {}
        self._event, self._get_error, self._write_error = event, get_error, write_error

    def get(self, **kwargs):
        self.kwargs["get"] = kwargs
        return _Request(self.log, "get", self._event, self._get_error)

    def patch(self, **kwargs):
        self.kwargs["patch"] = kwargs
        saved = {**self._event, **kwargs["body"]}
        return _Request(self.log, "patch", saved, self._write_error)

    def delete(self, **kwargs):
        self.kwargs["delete"] = kwargs
        return _Request(self.log, "delete", "", self._write_error)

    def insert(self, **kwargs):  # pragma: no cover - must never be reached
        raise AssertionError("these tools never insert")


class _Service:
    def __init__(self, **kwargs):
        self._events = _Events(**kwargs)

    def events(self):
        return self._events


def _writes(service):
    return [name for name, _ in service.events().log if name != "get"]


async def _move(service, **extra):
    return await update(
        service=service,
        user_google_email=ME,
        event_id="evt1",
        start_time="2030-01-03T10:00:00",
        end_time="2030-01-03T11:00:00",
        timezone="America/Chicago",
        **extra,
    )


# --- shape -------------------------------------------------------------------


def test_both_are_served_at_every_tier():
    for tier in ("core", "extended", "complete"):
        served = get_tools_for_tier(tier, ["calendar"])
        for name in TOOLS:
            assert name in served, (tier, name)


def test_neither_has_a_parameter_that_reaches_another_person():
    # The whole lists, so any parameter added later fails here first: a client that
    # trusts these names to mean "reaches nobody" must re-check before it ships.
    assert set(inspect.signature(update).parameters) == {
        "service",
        "user_google_email",
        "event_id",
        "calendar_id",
        "summary",
        "start_time",
        "end_time",
        "description",
        "location",
        "timezone",
        "reminders",
        "use_default_reminders",
        "transparency",
        "recurrence",
        "start_timezone",
        "end_timezone",
    }
    assert set(inspect.signature(delete).parameters) == {
        "service",
        "user_google_email",
        "event_id",
        "calendar_id",
    }


@pytest.mark.asyncio
async def test_a_guest_or_update_setting_is_refused_before_anything_is_sent():
    service = _Service(event=_own_event())
    for extra in (
        {"attendees": ["someone@example.com"]},
        {"send_updates": "all"},
        {"add_google_meet": True},
    ):
        with pytest.raises(TypeError):
            await _move(service, **extra)
        with pytest.raises(TypeError):
            await delete(
                service=service, user_google_email=ME, event_id="evt1", **extra
            )
    assert service.events().log == []


# --- the happy path ----------------------------------------------------------


@pytest.mark.asyncio
async def test_moves_an_own_event_after_a_fresh_read_with_its_etag_and_no_updates():
    service = _Service(event=_own_event())
    result = await _move(service, summary="Renamed", location="")
    events = service.events()
    assert [name for name, _ in events.log] == ["get", "patch"]
    assert events.log[1][1] == {"If-Match": '"etag-1"'}
    kwargs = events.kwargs["patch"]
    assert kwargs["sendUpdates"] == "none"
    assert kwargs["conferenceDataVersion"] == 0
    assert kwargs["calendarId"] == "primary" and kwargs["eventId"] == "evt1"
    assert kwargs["body"] == {
        "summary": "Renamed",
        "location": "",
        "start": {"dateTime": "2030-01-03T10:00:00", "timeZone": "America/Chicago"},
        "end": {"dateTime": "2030-01-03T11:00:00", "timeZone": "America/Chicago"},
    }
    assert "Successfully updated event 'Renamed'" in result
    assert "nobody was notified" in result


@pytest.mark.asyncio
async def test_deletes_an_own_event_after_a_fresh_read_with_its_etag_and_no_updates():
    service = _Service(event=_own_event())
    result = await delete(service=service, user_google_email=ME, event_id="evt1")
    events = service.events()
    assert [name for name, _ in events.log] == ["get", "delete"]
    assert events.log[1][1] == {"If-Match": '"etag-1"'}
    assert events.kwargs["delete"] == {
        "calendarId": "primary",
        "eventId": "evt1",
        "sendUpdates": "none",
    }
    assert "Successfully deleted event 'Made-up visit'" in result


@pytest.mark.asyncio
async def test_the_user_listed_alone_as_an_attendee_is_still_their_own_event():
    service = _Service(
        event=_own_event(attendees=[{"email": ME, "self": True, "organizer": True}])
    )
    await delete(service=service, user_google_email=ME, event_id="evt1")
    assert _writes(service) == ["delete"]


@pytest.mark.asyncio
async def test_an_event_the_user_made_on_a_secondary_calendar_counts_as_theirs():
    # On a secondary calendar the organizer is that calendar (self: True there) and
    # the creator is the user's address, not "self".
    service = _Service(
        event=_own_event(
            organizer={"email": "abc@group.calendar.google.com", "self": True},
            creator={"email": "Me@Example.com"},
        )
    )
    await delete(
        service=service,
        user_google_email=ME,
        event_id="evt1",
        calendar_id="abc@group.calendar.google.com",
    )
    assert _writes(service) == ["delete"]


@pytest.mark.asyncio
async def test_reminders_and_defaults():
    service = _Service(event=_own_event())
    await update(
        service=service,
        user_google_email=ME,
        event_id="evt1",
        reminders=[{"method": "popup", "minutes": 10}],
        use_default_reminders=True,
    )
    assert service.events().kwargs["patch"]["body"] == {
        "reminders": {
            "useDefault": False,
            "overrides": [{"method": "popup", "minutes": 10}],
        }
    }
    service = _Service(event=_own_event())
    await update(
        service=service,
        user_google_email=ME,
        event_id="evt1",
        use_default_reminders=True,
    )
    assert service.events().kwargs["patch"]["body"] == {
        "reminders": {"useDefault": True}
    }


# --- refusals ----------------------------------------------------------------

REFUSED = [
    (
        "a guest",
        {"attendees": [{"email": ME, "self": True}, {"email": "friend@example.com"}]},
        "it has 1 guest",
    ),
    (
        "two guests",
        {"attendees": [{"email": "a@example.com"}, {"email": "b@example.com"}]},
        "it has 2 guests",
    ),
    (
        "a room",
        {"attendees": [{"email": "room@resource.example", "resource": True}]},
        "it has 1 room booked",
    ),
    ("a partial guest list", {"attendeesOmitted": True}, "may have guests"),
    (
        "someone else organizes it",
        {"organizer": {"email": "boss@example.com"}},
        "the user isn't its organizer",
    ),
    (
        "someone else created it",
        {"creator": {"email": "partner@example.com"}},
        "someone else created it",
    ),
    ("out of office", {"eventType": "outOfOffice"}, "an out-of-office block"),
    ("focus time", {"eventType": "focusTime"}, "a focus-time block"),
    ("an unknown type", {"eventType": "newKind"}, "a newKind event"),
    ("already deleted", {"status": "cancelled"}, "already been deleted"),
    ("no etag", {"etag": None}, "version tag"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("label,overrides,words", REFUSED, ids=[r[0] for r in REFUSED])
async def test_refuses_with_the_reason_and_writes_nothing(label, overrides, words):
    for call in (
        lambda s: _move(s),
        lambda s: delete(service=s, user_google_email=ME, event_id="evt1"),
    ):
        service = _Service(event=_own_event(**overrides))
        with pytest.raises(UserInputError) as refused:
            await call(service)
        assert words in str(refused.value)
        assert str(refused.value).startswith("Nothing was ")
        assert _writes(service) == []


@pytest.mark.asyncio
async def test_an_invitation_names_every_reason():
    service = _Service(
        event=_own_event(
            attendees=[{"email": ME, "self": True}, {"email": "boss@example.com"}],
            organizer={"email": "boss@example.com"},
            creator={"email": "boss@example.com"},
        )
    )
    with pytest.raises(UserInputError) as refused:
        await delete(service=service, user_google_email=ME, event_id="evt1")
    message = str(refused.value)
    assert (
        "it has 1 guest and the user isn't its organizer and someone else created it"
        in message
    )
    assert (
        "boss@example.com" not in message
    )  # no addresses in an error that gets logged


@pytest.mark.asyncio
async def test_a_guest_added_after_the_read_is_refused_by_google_and_said_plainly():
    # Google answers 412 when the event's ETag no longer matches the read's.
    service = _Service(event=_own_event(), write_error=_http_error(412))
    with pytest.raises(UserInputError) as refused:
        await _move(service)
    assert "changed in Google Calendar a moment ago" in str(refused.value)
    service = _Service(event=_own_event(), write_error=_http_error(412))
    with pytest.raises(UserInputError):
        await delete(service=service, user_google_email=ME, event_id="evt1")


@pytest.mark.asyncio
async def test_a_missing_event_is_said_plainly():
    service = _Service(get_error=_http_error(404))
    with pytest.raises(UserInputError) as refused:
        await delete(service=service, user_google_email=ME, event_id="evt1")
    assert "there is no event 'evt1'" in str(refused.value)
    assert _writes(service) == []


@pytest.mark.asyncio
async def test_other_read_errors_pass_through_and_nothing_is_written():
    service = _Service(get_error=_http_error(500))
    with pytest.raises(HttpError):
        await _move(service)
    assert _writes(service) == []


@pytest.mark.asyncio
async def test_bad_input_is_refused_before_the_event_is_read():
    service = _Service(event=_own_event())
    with pytest.raises(UserInputError, match="both start_time and end_time"):
        await update(
            service=service,
            user_google_email=ME,
            event_id="evt1",
            start_time="2030-01-03T10:00:00",
        )
    with pytest.raises(UserInputError, match="no field to change"):
        await update(service=service, user_google_email=ME, event_id="evt1")
    assert service.events().log == []

"""
fork-local tests for the fork-local update_event_no_guests and
delete_event_no_guests tools (2026-11-29).

Their promise: they change or delete only an event that is the account's alone
(no guests, the account its organizer and creator, not a whole repeating
series), checked against the event as Google holds it right before the write,
the write conditional on that read's ETag, and no updates sent. These tests hold
each part of that, the shape (no parameter that reaches another person), and
the NAME lines in core/tool_tiers.yaml an upstream sync could drop. They run
against a fake: that Google answers 412 to a patch is not proven here.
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
PARTNER = "partner@example.com"
SECONDARY = "abc@group.calendar.google.com"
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
        "start": {
            "dateTime": "2030-01-02T15:00:00-06:00",
            "timeZone": "America/Chicago",
        },
        "end": {
            "dateTime": "2030-01-02T16:00:00-06:00",
            "timeZone": "America/Chicago",
        },
        "organizer": {"email": ME, "self": True},
        "creator": {"email": ME, "self": True},
    }
    event.update(overrides)
    return event


def _http_error(status):
    return HttpError(httplib2.Response({"status": status}), b"{}")


def _merge(old, patch):
    """Google's patch: nested objects merge, null clears a field, anything else replaces."""
    merged = dict(old)
    for key, value in patch.items():
        if value is None:
            merged.pop(key, None)
        elif isinstance(value, dict):
            merged[key] = _merge(merged.get(key) or {}, value)
        else:
            merged[key] = value
    return merged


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
    """events() of a fake Calendar service that records what is executed, in order."""

    def __init__(self, event=None, get_error=None, write_error=None):
        self.log = []
        self.kwargs = {}
        self.saved = None
        self._event, self._get_error, self._write_error = event, get_error, write_error

    def get(self, **kwargs):
        self.kwargs["get"] = kwargs
        return _Request(self.log, "get", self._event, self._get_error)

    def patch(self, **kwargs):
        self.kwargs["patch"] = kwargs
        self.saved = _merge(self._event, kwargs["body"])
        for side in ("start", "end"):
            # Google refuses a boundary that is both timed and all-day.
            assert not {"date", "dateTime"} <= set(self.saved[side]), self.saved[side]
        return _Request(self.log, "patch", self.saved, self._write_error)

    def delete(self, **kwargs):
        self.kwargs["delete"] = kwargs
        return _Request(self.log, "delete", "", self._write_error)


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


async def _delete(service, **extra):
    return await delete(service=service, user_google_email=ME, event_id="evt1", **extra)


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
@pytest.mark.parametrize("call", [_move, _delete])
async def test_a_guest_or_update_setting_is_refused_before_anything_is_sent(call):
    service = _Service(event=_own_event())
    for extra in (
        {"attendees": ["someone@example.com"]},
        {"send_updates": "all"},
        {"add_google_meet": True},
    ):
        with pytest.raises(TypeError):
            await call(service, **extra)
    assert service.events().log == []


# --- the account's own events --------------------------------------------------


@pytest.mark.asyncio
async def test_moves_an_own_event_after_a_fresh_read_with_its_etag_and_no_updates():
    service = _Service(event=_own_event())
    result = await _move(service, summary="Renamed", location="")
    events = service.events()
    assert events.log == [("get", {}), ("patch", {"If-Match": '"etag-1"'})]
    kwargs = dict(events.kwargs["patch"])
    body = kwargs.pop("body")
    assert kwargs == {
        "calendarId": "primary",
        "eventId": "evt1",
        "conferenceDataVersion": 0,
        "sendUpdates": "none",
    }
    assert set(body) == {"summary", "location", "start", "end"}
    assert events.saved["location"] == ""
    assert events.saved["start"] == {
        "dateTime": "2030-01-03T10:00:00",
        "timeZone": "America/Chicago",
    }
    assert "Successfully updated event 'Renamed'" in result


@pytest.mark.asyncio
async def test_deletes_an_own_event_after_a_fresh_read_with_its_etag_and_no_updates():
    service = _Service(event=_own_event())
    result = await _delete(service)
    events = service.events()
    assert events.log == [("get", {}), ("delete", {"If-Match": '"etag-1"'})]
    assert events.kwargs["delete"] == {
        "calendarId": "primary",
        "eventId": "evt1",
        "sendUpdates": "none",
    }
    assert "Successfully deleted event 'Made-up visit'" in result


@pytest.mark.asyncio
async def test_a_timed_event_can_become_all_day_and_back():
    service = _Service(event=_own_event())
    await update(
        service=service,
        user_google_email=ME,
        event_id="evt1",
        start_time="2030-01-03",
        end_time="2030-01-04",
    )
    all_day = service.events().saved
    assert all_day["start"] == {"date": "2030-01-03"}
    assert all_day["end"] == {"date": "2030-01-04"}

    service = _Service(event=all_day)
    await _move(service)
    assert service.events().saved["start"] == {
        "dateTime": "2030-01-03T10:00:00",
        "timeZone": "America/Chicago",
    }


OWN = [
    (
        "the account is its only attendee",
        {"attendees": [{"email": "Me@Example.com", "self": True}]},
    ),
    (
        "made by the account on a secondary calendar",
        {"organizer": {"email": SECONDARY, "self": True}, "creator": {"email": ME}},
    ),
    ("one date of a repeating event", {"recurringEventId": "series1"}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [_move, _delete])
@pytest.mark.parametrize("overrides", [o for _, o in OWN], ids=[o[0] for o in OWN])
async def test_still_counts_as_the_accounts_own(call, overrides):
    service = _Service(event=_own_event(**overrides))
    await call(service)
    assert len(_writes(service)) == 1


# --- refusals ------------------------------------------------------------------

# On a calendar a partner shared, "self" marks the partner, not the account.
PARTNERS_OWN = {
    "organizer": {"email": PARTNER, "self": True},
    "creator": {"email": PARTNER, "self": True},
}

REFUSED = [
    (
        "a guest",
        {"attendees": [{"email": ME, "self": True}, {"email": PARTNER}]},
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
        {"organizer": {"email": PARTNER}},
        "the user isn't its organizer",
    ),
    ("no organizer given", {"organizer": None}, "the user isn't its organizer"),
    (
        "someone else created it",
        {"creator": {"email": PARTNER}},
        "someone else created",
    ),
    ("no creator given", {"creator": None}, "someone else created it"),
    (
        "a partner's event on their shared calendar",
        PARTNERS_OWN,
        "the user isn't its organizer and someone else created it",
    ),
    (
        "the same, with the partner as a self attendee",
        {**PARTNERS_OWN, "attendees": [{"email": PARTNER, "self": True}]},
        "it has 1 guest and the user isn't its organizer",
    ),
    (
        "a partner's event on a shared secondary calendar",
        {
            "organizer": {"email": SECONDARY, "self": True},
            "creator": {"email": PARTNER},
        },
        "someone else created it",
    ),
    (
        "a whole repeating series",
        {"recurrence": ["RRULE:FREQ=WEEKLY"]},
        "a whole repeating series",
    ),
    ("out of office", {"eventType": "outOfOffice"}, "an out-of-office block"),
    ("focus time", {"eventType": "focusTime"}, "a focus-time block"),
    ("an unknown type", {"eventType": "newKind"}, "a newKind event"),
    ("already deleted", {"status": "cancelled"}, "already been deleted"),
    ("no version tag", {"etag": None}, "version tag"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [_move, _delete])
@pytest.mark.parametrize(
    "overrides,words", [r[1:] for r in REFUSED], ids=[r[0] for r in REFUSED]
)
async def test_refuses_with_the_reason_and_writes_nothing(call, overrides, words):
    service = _Service(event=_own_event(**overrides))
    with pytest.raises(UserInputError) as refused:
        await call(service, calendar_id=PARTNER)
    message = str(refused.value)
    assert message.startswith("Nothing was ")
    assert words in message
    assert "@" not in message  # refusals are logged, so they carry no addresses
    assert _writes(service) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [_move, _delete])
async def test_a_412_from_google_is_said_plainly(call):
    service = _Service(event=_own_event(), write_error=_http_error(412))
    with pytest.raises(UserInputError, match="changed in Google Calendar a moment ago"):
        await call(service)


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [_move, _delete])
async def test_a_missing_event_is_said_plainly_without_the_calendars_address(call):
    service = _Service(get_error=_http_error(404))
    with pytest.raises(UserInputError) as refused:
        await call(service, calendar_id=PARTNER)
    assert "no event with this ID" in str(refused.value)
    assert "@" not in str(refused.value)
    assert _writes(service) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("call", [_move, _delete])
async def test_other_read_errors_pass_through_and_nothing_is_written(call):
    service = _Service(get_error=_http_error(500))
    with pytest.raises(HttpError):
        await call(service)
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

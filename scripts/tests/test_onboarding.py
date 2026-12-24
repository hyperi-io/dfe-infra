#  Project:      dfe-infra
#  File:         scripts/tests/test_onboarding.py
#  Purpose:      The onboarding suite's wizard plan and the access summary the
#                deploy hands its launcher, checked without a browser or a cluster
#  Language:     Python
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
"""What the onboarding run expects, and what a deploy hands over, on fixtures.

The two halves that decide whether a run is strict live away from the browser:
which screens a deployment must show, and where the password the run signs in
with comes from. Both are exercised here on documents written by hand, so the
suite's judgement is testable without a deployment to point it at.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import re
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from _forge import FakeForge

SCRIPTS = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS))

import access_summary  # noqa: E402
from acceptance import clients, review  # noqa: E402
from acceptance.onboarding import run as onboarding_run  # noqa: E402
from acceptance.onboarding import wizard  # noqa: E402


def _dfe_ops():
    """dfe-ops as a module: it is an extensionless CLI, so import it by path."""
    spec = importlib.util.spec_from_loader(
        "dfe_ops",
        importlib.machinery.SourceFileLoader("dfe_ops", str(SCRIPTS / "dfe-ops")),
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ops = _dfe_ops()

OLD_RELEASE = ("oidc_provider", "organisations", "first_user", "admin_password")
NEW_RELEASE = ("oidc_provider", "organisations", "first_user")


class TestWhichScreensAreExpected:
    def test_an_engine_that_still_declares_admin_password_expects_the_reset_screen(
        self,
    ):
        assert wizard.RESET_BREAK_GLASS in wizard.expected_slugs(OLD_RELEASE)

    def test_an_engine_that_dropped_it_does_not(self):
        assert wizard.RESET_BREAK_GLASS not in wizard.expected_slugs(NEW_RELEASE)

    def test_the_other_screens_are_the_same_either_way(self):
        old = [
            s
            for s in wizard.expected_slugs(OLD_RELEASE)
            if s != wizard.RESET_BREAK_GLASS
        ]
        assert old == list(wizard.expected_slugs(NEW_RELEASE))

    def test_the_order_is_the_consoles_own(self):
        assert wizard.expected_slugs(OLD_RELEASE) == wizard.WIZARD_SLUGS

    def test_a_screen_the_deployment_does_not_ask_for_is_reported(self):
        expected = wizard.expected_slugs(NEW_RELEASE)
        seen = [wizard.WELCOME, wizard.ORGANISATION, wizard.RESET_BREAK_GLASS]

        assert wizard.unexpected_screens(expected, seen) == (wizard.RESET_BREAK_GLASS,)

    def test_a_run_that_met_only_expected_screens_reports_none(self):
        expected = wizard.expected_slugs(OLD_RELEASE)

        assert wizard.unexpected_screens(expected, expected) == ()

    def test_a_seeded_first_user_ends_the_wizard_at_the_organisation(self):
        expected = wizard.expected_slugs(
            NEW_RELEASE, pending=("oidc_provider", "organisations")
        )

        assert expected == (wizard.WELCOME, wizard.ORGANISATION)

    def test_every_step_pending_expects_every_screen(self):
        assert wizard.expected_slugs(
            NEW_RELEASE, pending=NEW_RELEASE
        ) == wizard.expected_slugs(NEW_RELEASE)

    def test_a_reset_screen_already_done_is_not_expected_again(self):
        pending = ("oidc_provider", "organisations", "first_user")

        assert wizard.RESET_BREAK_GLASS not in wizard.expected_slugs(
            OLD_RELEASE, pending=pending
        )

    def test_pending_steps_come_off_the_document(self):
        status = {
            "initial_setup": {
                "steps": list(NEW_RELEASE),
                "pending_steps": ["organisations"],
            }
        }

        assert wizard.pending_steps(status) == ("organisations",)

    def test_a_document_without_pending_steps_treats_every_step_as_pending(self):
        status = {"initial_setup": {"steps": list(NEW_RELEASE), "complete": False}}

        assert wizard.pending_steps(status) == NEW_RELEASE


class TestReadingTheEngineContract:
    def test_the_steps_come_off_the_document(self):
        status = {"initial_setup": {"steps": list(OLD_RELEASE), "complete": False}}

        assert wizard.engine_steps(status) == OLD_RELEASE
        assert not wizard.setup_complete(status)

    def test_a_document_without_the_block_refuses_rather_than_guessing(self):
        with pytest.raises(wizard.OnboardingError, match="initial_setup"):
            wizard.engine_steps({"oidc_providers": []})

    def test_a_finished_deployment_says_so(self):
        assert wizard.setup_complete({"initial_setup": {"steps": [], "complete": True}})


class TestHowAFieldIsFound:
    # The console renders a required field's label with an asterisk beside it and
    # an optional one with a trailing space, so both forms have to match.
    def test_a_required_field_is_found_through_its_marker(self):
        assert onboarding_run._label("Username").match("Username *")

    def test_an_optional_fields_trailing_space_is_tolerated(self):
        assert onboarding_run._label("Name").match("Name ")

    def test_a_label_with_no_marker_still_matches(self):
        assert onboarding_run._label("Display Name").match("Display Name")

    def test_a_shorter_label_does_not_match_a_longer_one(self):
        assert not onboarding_run._label("Name").match("Username *")

    def test_the_source_name_field_is_found_on_either_console(self):
        # ui v1.7.0 renders "Source Name *"; the rc.13 console renders "Source".
        pattern = onboarding_run._label(*onboarding_run.SOURCE_NAME_LABELS)

        assert pattern.match("Source Name *")
        assert pattern.match("Source")

    def test_the_source_name_labels_match_no_neighbouring_field(self):
        pattern = onboarding_run._label(*onboarding_run.SOURCE_NAME_LABELS)

        for neighbour in ("Display Name", "Source Type *", "Name *", "Field *"):
            assert not pattern.match(neighbour), neighbour


class _Control:
    def __init__(self, page, label=""):
        self._page, self._label = page, label

    def count(self):
        return 1 if self._label in self._page.offered else 0

    @property
    def first(self):
        return self

    @property
    def last(self):
        return self

    def or_(self, _other):
        return self

    def wait_for(self, state="visible", **_):
        if state == "hidden":
            self._page.hidden(self._label)

    def fill(self, value):
        self._page.filled[self._label] = value

    def click(self, **_):
        self._page.clicked(self._label)

    def check(self, **_):
        self._page.checked.append(self._label)

    def get_attribute(self, _name):
        return self._page.review_url


class _Page:
    """A console that lands each password on a scripted URL, or keeps it on the form."""

    def __init__(self, ui, landings, after_change="/setup", offered=(), review_url=""):
        self.ui, self.landings, self.url, self.filled = ui, landings, f"{ui}/login", {}
        self.after_change, self.logins = after_change, []
        self.offered, self.checked = set(offered), []
        self.review_url = review_url
        self.created = None
        self.changing = False
        if review_url:
            self.offered.add(onboarding_run.REVIEW_LINK)

    def goto(self, url, **_):
        self.url = url

    def get_by_role(self, _role, name="", **_):
        return _Control(self, name if isinstance(name, str) else "")

    def get_by_text(self, text, **_):
        return _Control(self, text)

    @contextlib.contextmanager
    def expect_response(self, predicate, **_):
        """The console's own reply to Add Source, as the browser saw it."""
        response = self.created
        assert predicate(response), "the predicate did not take the console's create"
        yield types.SimpleNamespace(value=response)

    def clicked(self, label):
        if label == "Login":
            self.logins.append(self.filled["Password"])
            self.url = (
                f"{self.ui}{self.landings.get(self.filled['Password'], '/login')}"
            )
        elif label == "Set password":
            # The button is a spinner until the change lands, and its name goes at once.
            self.changing = True
        elif label == "Continue":
            # Continuing past the review ends the session.
            self.url = f"{self.ui}/login"

    def hidden(self, label):
        """The form's fields go once the change has landed."""
        if self.changing and label == "Current Password":
            self.changing = False
            self.url = f"{self.ui}{self.after_change}"

    def wait_for_url(self, predicate, **_):
        if not predicate(self.url):
            raise _StubTimeoutError()


class _StubTimeoutError(Exception):
    pass


class _Driver:
    def __init__(self, landings, after_change="/setup", offered=(), review_url=""):
        self.ui = "https://dfe.example"
        self.page = _Page(self.ui, landings, after_change, offered, review_url)
        self.records = []

    def textbox(self, *names):
        return _Control(self.page, names[0])

    def button(self, *names):
        return _Control(self.page, names[0])

    def record(self, *row):
        self.records.append(row)


class _Dialog:
    """The step-up dialog, open or never opened."""

    def __init__(self, opens):
        self.opens, self.filled, self.clicked = opens, {}, []

    def wait_for(self, **_):
        if not self.opens:
            raise _StubTimeoutError()

    def get_by_label(self, label):
        return _DialogField(self, label)

    def get_by_role(self, _role, name="", **_):
        return _DialogField(self, name)


class _DialogField:
    def __init__(self, dialog, label):
        self._dialog, self._label = dialog, label

    def fill(self, value):
        self._dialog.filled[self._label] = value

    def click(self, **_):
        self._dialog.clicked.append(self._label)


class TestTheStepUpDialog:
    @pytest.fixture(autouse=True)
    def _no_browser(self, monkeypatch):
        stub = type(sys)("playwright.sync_api")
        stub.TimeoutError = _StubTimeoutError
        monkeypatch.setitem(sys.modules, "playwright", type(sys)("playwright"))
        monkeypatch.setitem(sys.modules, "playwright.sync_api", stub)

    @pytest.mark.parametrize(
        "opens", [True, False], ids=["console-asks", "console-before-step-up"]
    )
    def test_the_admin_password_answers_the_dialog_only_when_it_opens(self, opens):
        dialog = _Dialog(opens)
        driver = _Driver({})
        asked = []

        def get_by_role(role, name="", **_):
            asked.append((role, name))
            return dialog

        driver.page.get_by_role = get_by_role

        assert onboarding_run.confirm_step_up(driver, "admin-pw") is opens
        assert asked == [("dialog", "Confirm it's you")]
        assert dialog.filled == ({"Your password": "admin-pw"} if opens else {})
        assert dialog.clicked == (["Confirm"] if opens else [])


class TestTheFirstUserForm:
    @pytest.mark.parametrize(
        ("offered", "named"),
        [(("Name",), True), ((), False)],
        ids=["console-asks-for-a-name", "console-before-the-name-field"],
    )
    def test_the_name_is_filled_only_where_the_console_asks(self, offered, named):
        driver = _Driver({}, offered=offered)

        onboarding_run.fill_first_user(driver, "operator", "pw")

        filled = driver.page.filled
        assert filled["Username"] == "operator"
        assert filled["Email"] == "operator@acceptance.invalid"
        assert filled["Password"] == "pw"
        assert ("Name" in filled) is named
        if named:
            assert filled["Name"] == onboarding_run.FIRST_USER_NAME


class TestTheForcedChange:
    @pytest.fixture(autouse=True)
    def _no_browser(self, monkeypatch):
        stub = type(sys)("playwright.sync_api")
        stub.TimeoutError = _StubTimeoutError
        monkeypatch.setitem(sys.modules, "playwright", type(sys)("playwright"))
        monkeypatch.setitem(sys.modules, "playwright.sync_api", stub)

    def test_the_issued_password_leads_to_the_change(self):
        driver = _Driver({"issued": onboarding_run.CHANGE_PASSWORD_PATH})

        assert (
            onboarding_run.sign_in_as_admin(driver, "admin", "issued", "chosen")
            == "chosen"
        )
        assert driver.page.filled["Current Password"] == "issued"
        assert driver.page.filled["New Password"] == "chosen"

    def test_a_change_that_signs_the_admin_out_signs_back_in_with_the_new_password(
        self,
    ):
        driver = _Driver(
            {"issued": onboarding_run.CHANGE_PASSWORD_PATH, "chosen": "/setup"},
            after_change="/login",
        )

        assert (
            onboarding_run.sign_in_as_admin(driver, "admin", "issued", "chosen")
            == "chosen"
        )
        assert driver.page.logins == ["issued", "chosen"]
        assert driver.page.url.endswith("/setup")

    @pytest.mark.parametrize(
        ("link", "forge_named", "rows", "merged"),
        [
            pytest.param(
                True,
                True,
                [("account-review", "done"), ("review-merge", "done")],
                True,
                id="review-merged",
            ),
            pytest.param(
                True,
                False,
                [("account-review", "done"), ("review-merge", "failed")],
                False,
                id="review-with-no-forge-named",
            ),
            pytest.param(
                False,
                True,
                [("account-review", "done")],
                False,
                id="merge-command-only",
            ),
        ],
    )
    def test_a_reviewed_change_is_merged_and_the_admin_signs_back_in(
        self, forge, monkeypatch, link, forge_named, rows, merged
    ):
        url = forge.open_pull(7) if link else ""
        if not forge_named:
            monkeypatch.delenv(review.FORGE_URL_VAR)
        driver = _Driver(
            {"issued": onboarding_run.CHANGE_PASSWORD_PATH, "chosen": "/setup"},
            after_change=onboarding_run.CHANGE_PASSWORD_PATH,
            review_url=url,
        )

        assert (
            onboarding_run.sign_in_as_admin(driver, "admin", "issued", "chosen")
            == "chosen"
        )

        assert driver.page.logins == ["issued", "chosen"]
        assert driver.page.url.endswith("/setup")
        assert [(row[0], row[1]) for row in driver.records[:-1]] == rows
        assert driver.records[-1][0] == "change-password"
        assert (forge.pulls.get(("dfe-admin", "deploy", 7)) == "merged") is merged
        assert (
            (url in driver.records[0][2])
            if link
            else ("no review link" in driver.records[0][2])
        )
        if link and not forge_named:
            assert review.FORGE_URL_VAR in driver.records[1][2]

    def test_an_issued_password_let_straight_in_fails_the_run(self):
        driver = _Driver({"issued": "/setup"})

        with pytest.raises(wizard.OnboardingError, match="without the forced change"):
            onboarding_run.sign_in_as_admin(driver, "admin", "issued", "chosen")

    def test_a_password_already_changed_signs_straight_in(self):
        driver = _Driver({"chosen": "/sources"})

        assert (
            onboarding_run.sign_in_as_admin(driver, "admin", "issued", "chosen")
            == "chosen"
        )

    def test_a_second_ui_run_signs_in_with_what_the_first_changed_the_admin_to(self):
        changed_to = ops.ui_admin_password({}, "minted")
        first = _Driver(
            {"minted": onboarding_run.CHANGE_PASSWORD_PATH, changed_to: "/setup"},
            after_change="/login",
        )
        assert (
            onboarding_run.sign_in_as_admin(first, "admin", "minted", changed_to)
            == changed_to
        )
        # The minted password is dead now, so only the one the first run chose opens the console.
        second = _Driver({changed_to: "/setup"})

        signed_in_with = onboarding_run.sign_in_as_admin(
            second, "admin", "minted", ops.ui_admin_password({}, "minted")
        )

        assert signed_in_with == changed_to
        assert second.page.logins == ["minted", changed_to]

    def test_after_the_suites_reset_the_admin_changes_from_the_shipped_default(self):
        issued = ops.issued_admin_password({"default_credentials": True}, "minted")
        new = ops.ui_admin_password({}, "minted")
        driver = _Driver(
            {issued: onboarding_run.CHANGE_PASSWORD_PATH, new: "/setup"},
            after_change="/login",
        )

        assert onboarding_run.sign_in_as_admin(driver, "admin", issued, new) == new
        assert driver.page.filled["Current Password"] == ops.E2E_SEED_PASSWORD
        assert driver.page.logins == [ops.E2E_SEED_PASSWORD, new]


class TestTheAdminsNewPassword:
    def test_every_run_against_one_deploy_picks_the_same_one(self):
        assert ops.ui_admin_password({}, "minted") == ops.ui_admin_password(
            {}, "minted"
        )

    def test_a_redeploy_with_a_new_minted_password_moves_it(self):
        assert ops.ui_admin_password({}, "minted") != ops.ui_admin_password(
            {}, "reminted"
        )

    def test_it_clears_the_engines_floor_and_is_never_the_minted_one(self):
        password = ops.ui_admin_password({}, "minted")

        assert len(password) >= 12
        assert password != "minted"

    def test_a_password_the_caller_set_wins(self):
        settings = {ops.NEW_ADMIN_PASSWORD_VAR: "chosen-by-caller"}

        assert ops.ui_admin_password(settings, "minted") == "chosen-by-caller"

    def test_with_no_minted_password_it_still_clears_the_floor(self):
        assert len(ops.ui_admin_password({}, "")) >= 12


class _Response:
    def __init__(self, body):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self):
        return self._body


class TestWhichIssuedPasswordTheAdminIsOn:
    def test_the_suites_reset_leaves_it_on_the_shipped_default(self):
        assert (
            ops.issued_admin_password({"default_credentials": True}, "minted")
            == ops.E2E_SEED_PASSWORD
        )

    def test_otherwise_it_is_the_minted_one(self):
        assert (
            ops.issued_admin_password({"default_credentials": False}, "minted")
            == "minted"
        )

    def test_a_status_that_could_not_be_read_falls_back_to_the_minted_one(self):
        assert ops.issued_admin_password({}, "minted") == "minted"

    def test_the_status_is_read_off_the_engine(self):
        def opener(url, timeout):
            assert url == "http://engine/api/v1/auth/setup-status"
            return _Response(b'{"default_credentials": true}')

        assert ops.engine_setup_status("http://engine", opener=opener) == {
            "default_credentials": True
        }

    def test_an_engine_that_does_not_answer_gives_an_empty_status(self):
        def opener(url, timeout):
            raise ops.urllib.error.URLError("refused")

        assert ops.engine_setup_status("http://engine", opener=opener) == {}

    def test_a_body_that_is_not_a_document_gives_an_empty_status(self):
        assert (
            ops.engine_setup_status(
                "http://engine", opener=lambda *_a, **_k: _Response(b"[]")
            )
            == {}
        )


class TestTheSourceTheConsoleCreates:
    def test_a_console_that_offers_the_table_choice_gets_the_shared_table(self):
        driver = _Driver({}, offered={onboarding_run.SHARED_TABLE})

        onboarding_run.fill_source_form(driver, "onboard1")

        assert driver.page.checked == [onboarding_run.SHARED_TABLE]
        assert driver.page.filled["Source Name"] == "onboard1"
        assert driver.page.filled["Value"] == "onboard1"

    def test_a_console_without_the_choice_is_filled_as_before(self):
        driver = _Driver({})

        onboarding_run.fill_source_form(driver, "onboard1")

        assert driver.page.checked == []
        assert driver.page.filled["Field"] == "app"


class TestTheFirstUsersPassword:
    def test_it_never_inherits_an_issued_shipped_default(self):
        password = onboarding_run.first_user_password(
            ops.E2E_SEED_PASSWORD, "the-admins-new-one"
        )

        assert password == "the-admins-new-one"

    def test_without_a_new_admin_password_it_is_the_issued_one(self):
        assert onboarding_run.first_user_password("minted", "") == "minted"


URL = "http://dfe-forgejo.forgejo.svc.cluster.local:3000/dfe-admin/deploy/pulls/7"
CHOSEN = "chosen-pw"


class TestWhichRepliesWereHeld:
    @pytest.mark.parametrize(
        ("headers", "body"),
        [
            pytest.param(
                {"X-DFE-Review-Required": "true", "X-DFE-PR-Url": URL},
                None,
                id="headers",
            ),
            pytest.param(
                {"x-dfe-review-required": "true", "x-dfe-pr-url": URL},
                {},
                id="a-browsers-lowercase-headers",
            ),
            pytest.param(
                {}, {"review_required": True, "pr_url": URL}, id="write-result-body"
            ),
            pytest.param(
                {},
                {"git": {"merged": False, "pending": {"pr_url": URL}}},
                id="password-change",
            ),
        ],
    )
    def test_a_reply_that_names_a_review_is_held(self, headers, body):
        assert review.held_by(headers, body) == review.Held(URL)

    def test_a_held_write_that_names_no_review_is_still_held(self):
        assert review.held_by({"X-DFE-Review-Required": "true"}, None) == review.Held(
            ""
        )

    @pytest.mark.parametrize(
        ("headers", "body"),
        [
            pytest.param({}, {"applied": True}, id="direct-write"),
            pytest.param({"X-DFE-Review-Required": "false"}, None, id="header-false"),
            pytest.param(
                {}, {"review_required": False, "pr_url": URL}, id="body-false"
            ),
            pytest.param(
                {}, {"git": {"merged": True, "pending": None}}, id="password-merged"
            ),
            pytest.param(
                {},
                {"git": {"pending": {"command": "git merge dfe/x"}}},
                id="merge-command-no-forge",
            ),
            pytest.param({}, "text", id="not-a-document"),
        ],
    )
    def test_a_write_that_reached_main_is_not(self, headers, body):
        assert review.held_by(headers, body) is None

    @pytest.mark.parametrize(
        ("url", "pull"),
        [
            pytest.param(URL, ("dfe-admin", "deploy", 7), id="in-cluster-host"),
            pytest.param(
                "https://forge.example.test/dfe-admin/deploy/pulls/12/",
                ("dfe-admin", "deploy", 12),
                id="public-host",
            ),
            pytest.param(
                "http://forge/api/v1/repos/dfe-admin/deploy/pulls/3?x=1",
                ("dfe-admin", "deploy", 3),
                id="api-path",
            ),
            pytest.param("http://forge/dfe-admin/deploy", None, id="no-pull"),
            pytest.param("", None, id="no-link"),
        ],
    )
    def test_the_link_names_the_pull_whatever_host_it_carries(self, url, pull):
        assert review.Held(url).pull == pull


class _Clock:
    """Seconds the run has waited, advanced by its own sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += max(seconds, 1.0)


def _forge(server: FakeForge) -> review.Forge:
    return review.Forge(server.url, server.USER, server.PASSWORD)


class TestMergingAReview:
    def test_the_pull_is_merged_on_the_forwarded_forge_not_the_host_the_link_names(
        self, forge
    ):
        link = forge.open_pull(7)

        merged = _forge(forge).merge(review.Held(link))

        assert merged == "merged (200)"
        assert forge.pulls[("dfe-admin", "deploy", 7)] == "merged"
        assert forge.merges() == [
            ("POST", "/api/v1/repos/dfe-admin/deploy/pulls/7/merge")
        ]

    def test_a_forge_still_checking_the_branch_is_retried_until_it_takes_the_merge(
        self, forge
    ):
        forge.busy = 2
        clock = _Clock()

        merged = _forge(forge).merge(
            review.Held(forge.open_pull(7)), sleep=clock.sleep, clock=clock
        )

        assert merged == "merged (200)"
        assert len(forge.merges()) == 3
        assert clock.slept == [review.POLL_SECONDS] * 2

    def test_a_pull_somebody_already_merged_is_merged(self, forge):
        forge.open_pull(7)
        forge.pulls[("dfe-admin", "deploy", 7)] = "merged"

        assert "already merged" in _forge(forge).merge(review.Held(URL))

    @pytest.mark.parametrize(
        ("state", "said"),
        [
            pytest.param("closed", "closed", id="closed-unmerged"),
            pytest.param(None, "404", id="no-such-pull"),
        ],
    )
    def test_a_review_that_cannot_be_merged_says_why(self, forge, state, said):
        if state:
            forge.pulls[("dfe-admin", "deploy", 7)] = state

        with pytest.raises(review.ReviewError, match=said):
            _forge(forge).merge(review.Held(URL))

    def test_a_wrong_login_is_refused_at_once_and_its_reply_never_shows_the_password(
        self, forge
    ):
        forge.open_pull(7)

        with pytest.raises(review.ReviewError) as refused:
            review.Forge(forge.url, forge.USER, forge.PASSWORD + "-wrong").merge(
                review.Held(URL)
            )

        assert "401" in str(refused.value)
        assert forge.PASSWORD not in str(refused.value)
        assert len(forge.merges()) == 1

    def test_a_forge_that_never_answers_fails_at_the_deadline(self):
        clock = _Clock()

        with pytest.raises(review.ReviewError, match=r"within 5s.*did not answer"):
            review.Forge("http://127.0.0.1:9", "u", "p").merge(
                review.Held(URL), deadline=5.0, sleep=clock.sleep, clock=clock
            )

    def test_a_link_that_names_no_pull_is_refused(self):
        with pytest.raises(review.ReviewError, match="names no pull"):
            review.Forge("http://127.0.0.1:9", "u", "p").merge(
                review.Held("http://forge/x")
            )


class TestSettlingAHeldWrite:
    def test_with_no_forge_named_the_step_fails_and_says_it_cannot_be_reached(self):
        outcome = review.settle(review.Held(URL), "POST /sources")

        assert not outcome.ok
        assert review.FORGE_URL_VAR in outcome.detail
        assert URL in outcome.detail
        assert outcome.row().status == "failed"

    def test_a_merged_write_is_waited_for_until_the_engine_shows_it(self, forge):
        clock, reads = _Clock(), []

        def shown() -> bool:
            reads.append(clock.now)
            return len(reads) == 3

        outcome = review.settle(
            review.Held(forge.open_pull(7)),
            "POST /sources",
            shown,
            sleep=clock.sleep,
            clock=clock,
        )

        assert outcome.ok
        assert len(reads) == 3
        assert "merged (200)" in outcome.detail
        assert "the engine showed it after" in outcome.detail
        assert outcome.row().slug == review.SLUG

    def test_an_engine_that_never_shows_it_fails_after_the_merge(self, forge):
        clock = _Clock()

        outcome = review.settle(
            review.Held(forge.open_pull(7)),
            "POST /sources",
            lambda: False,
            deadline=5.0,
            sleep=clock.sleep,
            clock=clock,
        )

        assert not outcome.ok
        assert (
            "merged (200), and the engine did not show it within 5s" in outcome.detail
        )

    def test_an_engine_that_drops_a_read_is_waited_for_not_failed(self, forge):
        clock, reads = _Clock(), []

        def shown() -> bool:
            reads.append(1)
            if len(reads) == 1:
                raise OSError("connection reset")
            return True

        outcome = review.settle(
            review.Held(forge.open_pull(7)),
            "PUT /sources/x",
            shown,
            sleep=clock.sleep,
            clock=clock,
        )

        assert outcome.ok
        assert len(reads) == 2

    def test_a_review_that_will_not_merge_is_never_waited_for(self, forge):
        asked = []

        outcome = review.settle(
            review.Held(URL),
            "PUT /sources/x",
            lambda: asked.append(1) or True,
            forge=review.Forge(forge.url, forge.USER, "wrong"),
        )

        assert not outcome.ok
        assert asked == []


def _scripted(engine: clients.Engine, answers) -> list[tuple[str, str]]:
    """Answer the engine's calls from *answers*, a function of (method, path, body)."""
    sent: list[tuple[str, str]] = []

    def request(method, path, body=None, *, auth=True):
        sent.append((method, path))
        return answers(method, path, body)

    engine._request = request
    engine.token = "t"
    return sent


def held_reply(status: int, body: dict, url: str = URL) -> clients.Reply:
    return clients.Reply(
        status,
        {"review_required": True, "pr_url": url, **body},
        {"X-DFE-Review-Required": "true", "X-DFE-PR-Url": url},
    )


class TestAnEngineWriteTheDeploymentHeld:
    @pytest.fixture(autouse=True)
    def _fast(self, monkeypatch):
        monkeypatch.setattr(review, "POLL_SECONDS", 0.0)

    def test_a_held_create_is_merged_and_waited_for_until_the_source_reads_back(
        self, forge
    ):
        link = forge.open_pull(7)
        engine = clients.Engine("https://dfe.example", "admin", "pw", rows=[])
        reads = []

        def answers(method, path, body):
            if method == "POST":
                return held_reply(202, {"source": "s1"}, link)
            reads.append(path)
            return clients.Reply(200 if len(reads) > 2 else 404, {})

        _scripted(engine, answers)

        reply = engine.call("POST", "/sources", {"source": "s1"})

        assert reply.status == 202
        assert reply.settled is not None
        assert reply.settled.ok
        assert reads == ["/sources/s1"] * 3
        assert forge.pulls[("dfe-admin", "deploy", 7)] == "merged"
        (row,) = engine.rows
        assert (row.slug, row.status) == ("review-merge", "done")
        assert link in row.detail
        assert "merged (200)" in row.detail

    @pytest.mark.parametrize(
        ("method", "path", "answer"),
        [
            pytest.param(
                "POST", "/sources", clients.Reply(201, {"source": "s1"}), id="create"
            ),
            pytest.param(
                "PUT", "/sources/s1", clients.Reply(200, {"source": "s1"}), id="update"
            ),
            pytest.param(
                "DELETE",
                "/sources/s1",
                clients.Reply(200, {"source": "s1"}),
                id="delete",
            ),
            pytest.param(
                "POST",
                "/sources/s1/deploy",
                clients.Reply(200, {"applied": True, "version": "1.0.0"}),
                id="deploy",
            ),
        ],
    )
    def test_a_direct_write_makes_no_forge_call_and_no_row(
        self, forge, method, path, answer
    ):
        engine = clients.Engine("https://dfe.example", "admin", "pw", rows=[])
        sent = _scripted(engine, lambda *_: answer)

        reply = engine.call(method, path, {"source": "s1"})

        assert reply is answer
        assert reply.settled is None
        assert sent == [(method, path)]
        assert forge.calls == []
        assert engine.rows == []

    def test_a_read_is_never_settled_even_when_its_body_says_review_required(
        self, forge
    ):
        engine = clients.Engine("https://dfe.example", "admin", "pw", rows=[])
        _scripted(engine, lambda *_: held_reply(200, {}))

        engine.call("GET", "/sources/s1")

        assert forge.calls == []

    def test_a_held_write_with_no_forge_named_fails_the_step_and_the_table_says_so(
        self,
    ):
        engine = clients.Engine("https://dfe.example", "admin", "pw", rows=[])
        _scripted(engine, lambda *_: held_reply(202, {"source": "s1"}))

        with pytest.raises(review.ReviewError, match=review.FORGE_URL_VAR):
            engine.call("POST", "/sources", {"source": "s1"})

        (row,) = engine.rows
        assert row.status == "failed"
        assert "forge is not reachable" in row.detail

    def test_a_held_deploy_is_waited_for_until_the_engine_applies_it(self, forge):
        link = forge.open_pull(9)
        engine = clients.Engine("https://dfe.example", "admin", "pw", rows=[])
        reads = []

        def answers(method, path, body):
            if method == "POST":
                return held_reply(200, {"version": "1.0.0", "applied": False}, link)
            reads.append(path)
            record = {"applied": len(reads) > 2}
            return clients.Reply(
                200, {"versions": {"1.0.0": {"source_deployment": record}}}
            )

        _scripted(engine, answers)

        reply = engine.call("POST", "/sources/s1/deploy")

        assert reply.settled is not None
        assert len(reads) == 3
        assert "the engine showed it" in engine.rows[0].detail

    def test_a_held_catalogue_create_is_waited_for_on_every_source_it_held(self, forge):
        link = forge.open_pull(4)
        engine = clients.Engine("https://dfe.example", "admin", "pw", rows=[])
        shown = set()

        def answers(method, path, body):
            if method == "POST":
                return held_reply(
                    200, {"created": [], "awaiting_review": ["a", "b"]}, link
                )
            shown.add(path)
            return clients.Reply(200, {})

        _scripted(engine, answers)

        engine.call("POST", "/sources/from-catalogue", {"entries": []})

        assert shown == {"/sources/a", "/sources/b"}

    def test_the_forced_password_change_merges_the_review_it_opened(self, forge):
        link = forge.open_pull(5)
        engine = clients.Engine(
            "https://dfe.example", "admin", "issued", new_password=CHOSEN, rows=[]
        )

        def request(method, path, body=None, *, auth=True):
            if path == "/auth/login":
                return clients.Reply(
                    200, {"access_token": "t", "password_change_required": True}
                )
            return clients.Reply(
                200,
                {
                    "message": "password reset",
                    "git": {"merged": False, "pending": {"pr_url": link}},
                },
            )

        engine._request = request

        engine.login()

        assert engine.password == CHOSEN
        assert forge.pulls[("dfe-admin", "deploy", 5)] == "merged"
        assert [row.status for row in engine.rows] == ["done"]


class _EngineHttp:
    """The engine's source routes over HTTP, for the delete urllib sends itself."""

    def __init__(self, link: str) -> None:
        self.link, self.removed = link, False
        engine = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send(self, status, body, headers=()):
                raw = json.dumps(body).encode()
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_DELETE(self):
                self._send(
                    200,
                    {
                        "source": "s1",
                        "message": "awaiting review",
                        "review_required": True,
                        "pr_url": engine.link,
                    },
                    [("X-DFE-Review-Required", "true"), ("X-DFE-PR-Url", engine.link)],
                )

            def do_GET(self):
                self._send(200, {"items": [] if engine.removed else [{"name": "s1"}]})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class TestRemovingASourceTheDeploymentHeld:
    def test_a_held_delete_is_merged_before_the_source_is_checked_gone(
        self, forge, monkeypatch
    ):
        monkeypatch.setattr(clients.time, "sleep", lambda _s: None)
        link = forge.open_pull(11)
        engine = _EngineHttp(link)
        merge = review.Forge.merge

        def merge_then_remove(self, held, **kwargs):
            merged = merge(self, held, **kwargs)
            engine.removed = True
            return merged

        monkeypatch.setattr(review.Forge, "merge", merge_then_remove)
        try:
            line = clients.remove_source(engine.url, True, "t", "s1", 5.0)
        finally:
            engine.close()

        assert line.startswith("removed s1")
        assert link in line
        assert forge.pulls[("dfe-admin", "deploy", 11)] == "merged"

    def test_a_held_delete_that_cannot_be_merged_is_not_reported_removed(self):
        engine = _EngineHttp(URL)
        try:
            line = clients.remove_source(engine.url, True, "t", "s1", 5.0)
        finally:
            engine.close()

        assert line.startswith("could NOT remove s1")
        assert review.FORGE_URL_VAR in line


class _Reply:
    """A reply the browser saw, as Playwright hands it over."""

    def __init__(self, status: int, headers: dict, body: object) -> None:
        self.status, self.headers, self._body = status, headers, body
        self.url = "https://dfe.example/api/v1/sources"
        self.request = types.SimpleNamespace(method="POST")

    def json(self):
        if isinstance(self._body, str):
            raise ValueError("not json")
        return self._body

    def text(self):
        return str(self._body)


class TestAddingTheSourceThroughTheConsole:
    @pytest.fixture(autouse=True)
    def _fast(self, monkeypatch):
        monkeypatch.setattr(review, "POLL_SECONDS", 0.0)

    def _driver(self, reply: _Reply) -> _Driver:
        driver = _Driver({})
        driver.page.created = reply
        driver.page.offered.add("Source created successfully")
        return driver

    def test_a_direct_create_waits_for_the_consoles_toast_and_calls_no_forge(
        self, forge
    ):
        driver = self._driver(_Reply(201, {}, {"source": "s1"}))

        name = onboarding_run.add_source(driver)

        assert name.startswith("acceptance-onboard-")
        assert [row[:2] for row in driver.records] == [("create-source", "done")]
        assert forge.calls == []

    def test_a_held_create_is_merged_then_read_back_through_the_engine(self, forge):
        link = forge.open_pull(7)
        reply = _Reply(
            202,
            {"x-dfe-review-required": "true", "x-dfe-pr-url": link},
            {"review_required": True, "pr_url": link},
        )
        driver = self._driver(reply)
        engine = clients.Engine("https://dfe.example", "admin", "pw")
        reads = []

        def answers(method, path, body):
            reads.append(path)
            return clients.Reply(200 if len(reads) > 1 else 404, {})

        _scripted(engine, answers)

        name = onboarding_run.add_source(driver, engine)

        assert reads == [f"/sources/{name}"] * 2
        assert [row[:2] for row in driver.records] == [
            ("review-merge", "done"),
            ("create-source", "done"),
        ]
        assert "after its review merged" in driver.records[1][2]
        assert forge.pulls[("dfe-admin", "deploy", 7)] == "merged"

    def test_a_held_create_with_no_forge_named_fails_the_step(self):
        reply = _Reply(
            202,
            {"x-dfe-review-required": "true"},
            {"review_required": True, "pr_url": URL},
        )
        driver = self._driver(reply)

        with pytest.raises(review.ReviewError, match=review.FORGE_URL_VAR):
            onboarding_run.add_source(driver)

        assert [row[:2] for row in driver.records] == [("review-merge", "failed")]


@pytest.mark.parametrize(
    ("status", "body", "row"),
    [
        (200, {"sync": {"status": "Synced"}}, ("done", "as Synced")),
        (200, {"reporting": True, "sync": None}, ("failed", "returned 200 with no")),
        (404, {"detail": "no such app"}, ("failed", "returned 404 with no")),
        (502, "bad gateway", ("failed", "returned 502 with no")),
    ],
)
def test_the_engine_must_say_what_argo_cd_reports(status, body, row) -> None:
    engine = clients.Engine("https://dfe.example", "admin", "pw")
    _scripted(engine, lambda *_: clients.Reply(status, body))

    result = onboarding_run.argo_status(engine)

    assert result.status == row[0]
    assert row[1] in result.detail


class TestTheRunsVerdict:
    def test_any_failed_step_fails_the_run(self):
        results = [
            wizard.StepResult(wizard.WELCOME, "done", ""),
            wizard.StepResult(wizard.LOGIN, "failed", "no Skip for now control"),
        ]

        assert wizard.exit_code(results) == 1

    def test_a_tolerated_screen_does_not(self):
        results = [
            wizard.StepResult(wizard.WELCOME, "done", ""),
            wizard.StepResult(
                wizard.RESET_BREAK_GLASS, "tolerated", "this engine asks for it"
            ),
        ]

        assert wizard.exit_code(results) == 0

    def test_the_table_carries_a_row_per_step(self):
        results = [
            wizard.StepResult(wizard.WELCOME, "done", "opened"),
            wizard.StepResult(wizard.COMPLETE, "done", "finished"),
        ]

        table = wizard.report_table(results)

        assert len(table.splitlines()) == 3
        assert wizard.WELCOME in table

    def test_each_row_carries_the_utc_time_it_was_recorded(self):
        before = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        row = wizard.StepResult(wizard.WELCOME, "done", "opened")
        after = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", row.at)
        assert before <= row.at <= after

    def test_the_table_shows_when_each_step_happened(self):
        results = [
            wizard.StepResult(
                wizard.WELCOME, "done", "opened", at="2026-10-17T01:02:03Z"
            ),
            wizard.StepResult(
                wizard.COMPLETE, "failed", "stuck", at="2026-10-17T01:09:30Z"
            ),
        ]

        header, first, second = wizard.report_table(results).splitlines()

        assert header.split()[:3] == ["at", "step", "status"]
        assert first.startswith(f"2026-10-17T01:02:03Z  {wizard.WELCOME}")
        assert second.startswith(f"2026-10-17T01:09:30Z  {wizard.COMPLETE}")


class TestTheAccessSummaryTheDeployHandsOver:
    def test_it_carries_both_minted_logins_and_what_to_do_next(self):
        body = access_summary.render(
            "https://dfe.example",
            "https://dfe.example/api/v1",
            ("admin", "adminpw"),
            ("breakglass", "glasspw"),
        )

        assert "https://dfe.example" in body
        assert "adminpw" in body
        assert "glasspw" in body
        for line in access_summary.NEXT_STEPS:
            assert line in body

    def test_what_it_writes_is_what_it_reads_back(self):
        body = access_summary.render(
            "https://dfe.example",
            "https://dfe.example/api/v1",
            ("admin", "adminpw"),
            ("breakglass", "glasspw"),
        )

        assert access_summary.parse(body) == {
            access_summary.ADMIN_LABEL: ("admin", "adminpw"),
            access_summary.BREAKGLASS_LABEL: ("breakglass", "glasspw"),
        }

    def test_it_is_readable_only_by_the_person_who_ran_the_deploy(self, tmp_path):
        path = access_summary.write(
            tmp_path / "run" / access_summary.FILENAME, "body\n"
        )

        assert path.stat().st_mode & 0o077 == 0

    def test_the_run_directory_is_the_repos_gitignored_scratch(self, tmp_path):
        assert (
            access_summary.run_dir(tmp_path, "2.2.0", "slim")
            == tmp_path / ".tmp" / "2.2.0-slim"
        )


class TestWhereTheAdminPasswordComesFrom:
    def _summary(self, tmp_path):
        return access_summary.write(
            tmp_path / access_summary.FILENAME,
            access_summary.render(
                "u", "e", ("admin", "fromsummary"), ("breakglass", "bg")
            ),
        )

    def test_the_launchers_summary_wins_so_a_test_signs_in_as_a_human_would(
        self, tmp_path
    ):
        path = self._summary(tmp_path)

        assert ops.admin_credential(
            "docker",
            settings={ops.DOCKER_ADMIN_PASSWORD_KEY: "fromenv"},
            access_summary=path,
        ) == ("admin", "fromsummary")

    def test_a_summary_with_no_admin_row_refuses_rather_than_falling_through(
        self, tmp_path
    ):
        path = tmp_path / access_summary.FILENAME
        path.write_text("# nothing here\n", encoding="utf-8")

        with pytest.raises(ops.CredentialNotFoundError, match="no admin row"):
            ops.admin_credential("docker", settings={}, access_summary=path)

    def test_docker_reads_the_key_make_init_wrote(self):
        assert ops.admin_credential(
            "docker",
            settings={
                ops.DOCKER_ADMIN_USER_KEY: "root",
                ops.DOCKER_ADMIN_PASSWORD_KEY: "minted",
            },
        ) == ("root", "minted")

    def test_a_fed_password_covers_a_lane_that_cannot_be_read_back(self):
        assert ops.admin_credential(
            "docker", settings={ops.FED_ADMIN_PASSWORD_VAR: "fedin"}
        ) == ("admin", "fedin")

    def test_a_docker_stack_with_nothing_to_read_says_where_to_look(self):
        with pytest.raises(
            ops.CredentialNotFoundError, match=ops.DOCKER_ADMIN_PASSWORD_KEY
        ):
            ops.admin_credential("docker", settings={})

    def test_an_unknown_lane_is_refused(self):
        with pytest.raises(ValueError, match="docker or k8s"):
            ops.admin_credential("vm", settings={})


class TestTheBrowsersHostMap:
    """Chromium keeps only the last --host-resolver-rules, so the map is one flag."""

    def test_every_mapped_host_rides_in_one_flag(self):
        args = onboarding_run.resolver_args(
            [("dfe.example.test", "192.0.2.10"), ("hyperdx.example.test", "192.0.2.10")]
        )
        assert args == [
            "--host-resolver-rules=MAP dfe.example.test 192.0.2.10, "
            "MAP hyperdx.example.test 192.0.2.10"
        ]

    def test_no_map_adds_no_flag(self):
        assert onboarding_run.resolver_args([]) == []

    def test_every_route_host_under_the_consoles_domain_is_mapped(self, monkeypatch):
        """The console frames HyperDX on its own hostname, which must resolve too."""
        routes = {
            "items": [
                {"spec": {"hostnames": ["dfe.single.example.test"]}},
                {"spec": {"hostnames": ["hyperdx.single.example.test"]}},
                {"spec": {"hostnames": ["*.single.example.test"]}},
                {"spec": {"hostnames": ["other.example.org"]}},
            ]
        }
        monkeypatch.setattr(ops, "_kubectl_json", lambda _argv: (0, routes, ""))
        assert ops._route_hosts(["kubectl"], "dfe.single.example.test") == [
            "dfe.single.example.test",
            "hyperdx.single.example.test",
        ]

    def test_an_unreadable_route_list_still_maps_the_console(self, monkeypatch):
        monkeypatch.setattr(ops, "_kubectl_json", lambda _argv: (1, {}, "forbidden"))
        assert ops._route_hosts(["kubectl"], "dfe.single.example.test") == [
            "dfe.single.example.test"
        ]


class TestSuiteOrder:
    def test_all_runs_onboarding_first(self):
        assert ops.suite_steps("all")[0] == ops.ONBOARDING_SUITE

    def test_all_proves_a_fresh_deploy_without_the_seeded_source(self):
        assert ops.suite_steps("all") == (ops.ONBOARDING_SUITE, "flows")

    def test_a_suite_that_needs_a_seeded_source_is_not_a_named_suite(self):
        assert "filebeat" not in ops.SUITES

    def test_a_named_suite_runs_only_itself(self):
        assert ops.suite_steps("flows") == ("flows",)


def test_redact_replaces_every_secret_longest_first() -> None:
    """A secret containing another is replaced whole, never left half shown."""
    text = "login as admin with hunter2-new, then hunter2, token tok-1"
    out = wizard.redact(text, ("hunter2", "hunter2-new", "", "tok-1"))
    assert out == "login as admin with [redacted], then [redacted], token [redacted]"

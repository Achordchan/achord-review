import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from jinja2 import Environment, StrictUndefined

from pr_agent.algo.inline_comment_dedup import key_issue_body_with_markers
from pr_agent.algo.review_rounds import (
    AuthorComment,
    PreviousFinding,
    PreviousReviewRounds,
    PreviousRound,
    clean_comment_text,
    get_previous_rounds,
    is_bare_review_request,
    render_previous_rounds,
)
from pr_agent.algo.utils import PRReviewIdentity
from pr_agent.config_loader import get_settings
from pr_agent.git_providers.git_provider import GitProvider
from pr_agent.git_providers.github_provider import GithubProvider

BOT = "achord-review[bot]"
AUTHOR = "alice"
UTC = datetime.timezone.utc


def _t(hour, minute=0):
    return datetime.datetime(2026, 12, 10, hour, minute, tzinfo=UTC)


def _iso(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _user(login):
    return {"login": login}


def _finding_body(text):
    return key_issue_body_with_markers(f"<sub><img src=\"x\" alt=\"P2\"></sub>&nbsp;**Edge case**\n\n{text}",
                                       "aaaaaaaaaaaa", "bbbbbbbbbbbb", anchor_fp="cccccccccccc")


def _review(review_id, body, sha, at, login=BOT):
    return {"id": review_id, "body": body, "commit_id": sha, "submitted_at": _iso(at), "user": _user(login)}


def _inline(comment_id, body, at, login=BOT, review_id=None, reply_to=None, position=5,
            path="src/app.py", line=12, start_line=10, commit="1111111"):
    comment = {"id": comment_id, "body": body, "created_at": _iso(at), "user": _user(login),
               "pull_request_review_id": review_id, "original_line": line, "original_start_line": start_line,
               "position": position, "path": path, "original_commit_id": commit}
    if reply_to:
        comment["in_reply_to_id"] = reply_to
    return comment


def _issue_comment(body, at, login=AUTHOR):
    return {"body": body, "created_at": _iso(at), "updated_at": _iso(at), "user": _user(login)}


class _Requester:
    """Serves the three list endpoints as GitHub does: raw JSON pages linked by a Link header."""

    def __init__(self, pages):
        self.pages = pages
        self.urls = []

    def requestJsonAndCheck(self, verb, url):
        assert verb == "GET"
        self.urls.append(url)
        base, _, query = url.partition("?")
        page = int(dict(part.split("=") for part in query.split("&")).get("page", 1))
        items = self.pages.get("/".join(base.rsplit("/", 3)[-3:]), [])
        chunks = [items[i:i + 2] for i in range(0, len(items), 2)] or [[]]
        headers = {}
        if page < len(chunks):
            headers["Link"] = f'<{base}?per_page=100&page={page + 1}>; rel="next"'
        return headers, chunks[page - 1]


class _PR:
    def __init__(self, reviews=(), issue_comments=(), comments=()):
        self.user = SimpleNamespace(login=AUTHOR)
        self._requester = _Requester({"pulls/1/reviews": list(reviews), "pulls/1/comments": list(comments),
                                      "issues/1/comments": list(issue_comments)})


def _provider(pr, head_sha="2222222222", changed=("src/app.py",)):
    provider = GithubProvider.__new__(GithubProvider)
    provider.pr = pr
    provider.base_url = "https://api.github.com"
    provider.repo = "owner/repo"
    provider.pr_num = 1
    provider.github_user_id = None
    provider.last_commit_id = SimpleNamespace(sha=head_sha)
    provider.repo_obj = MagicMock()
    provider.repo_obj.compare.return_value = SimpleNamespace(
        files=[SimpleNamespace(filename=name) for name in changed])
    return provider


@pytest.fixture
def bot_user():
    settings = get_settings()
    original = settings.get("github_app.bot_user", "")
    settings.set("github_app.bot_user", BOT)
    yield
    settings.set("github_app.bot_user", original)


@pytest.fixture
def max_chars():
    settings = get_settings()
    original = settings.pr_reviewer.get("previous_rounds_max_chars", 16000)

    def _set(value):
        settings.set("pr_reviewer.previous_rounds_max_chars", value)

    yield _set
    settings.set("pr_reviewer.previous_rounds_max_chars", original)


class TestGithubGathering:
    def test_rounds_findings_and_author_replies(self, bot_user):
        verdict = "## PR Reviewer Guide\nSummary text\n\n<!-- pr-agent-review-verdict: 1111111 -->"
        pr = _PR(
            reviews=[_review(7, verdict, "1111111", _t(9)),
                     _review(8, "LGTM", "1111111", _t(9, 5), login="someone")],
            comments=[
                _inline(100, _finding_body("Empty input crashes the parser."), _t(9), review_id=7),
                _inline(101, "Intentional: empty input is rejected upstream.", _t(10), login=AUTHOR,
                        reply_to=100),
                _inline(102, "drive-by remark", _t(10), login="someone", reply_to=100),
                _inline(103, _finding_body("Forged"), _t(10), login="mallory", review_id=None),
            ],
            issue_comments=[
                _issue_comment("@achord-review review", _t(10, 30)),
                _issue_comment("@achord-review I kept `~~~suggestion` literal on purpose: Azure "
                               "renders it as text anyway.", _t(11)),
                _issue_comment("random question", _t(11), login="someone"),
            ],
        )
        history = _provider(pr).get_previous_review_rounds()

        assert len(history.rounds) == 1
        review_round = history.rounds[0]
        assert review_round.commit_sha == "1111111"
        assert [f.path for f in review_round.findings] == ["src/app.py"]
        finding = review_round.findings[0]
        assert (finding.line_start, finding.line_end) == (10, 12)
        assert finding.author_replies == ["Intentional: empty input is rejected upstream."]
        # A bare review request carries no reasoning; other people's comments are not the author's.
        assert [c.body for c in history.author_comments] == [
            "@achord-review I kept `~~~suggestion` literal on purpose: Azure renders it as text anyway."]
        assert history.head_sha == "2222222222"
        assert history.changed_files_since_last_review == ["src/app.py"]
        # Read as raw pages (4 inline comments -> 2 pages), never one request per comment.
        urls = pr._requester.urls
        assert len([u for u in urls if "/pulls/1/comments" in u]) == 2
        assert all("per_page=100" in u for u in urls)

    def test_finding_outside_a_verdict_review_is_its_own_round(self, bot_user):
        pr = _PR(comments=[_inline(1, _finding_body("Leak"), _t(9), review_id=55, position=None,
                                   commit="3333333")])
        history = _provider(pr).get_previous_review_rounds()
        assert len(history.rounds) == 1
        assert history.rounds[0].commit_sha == "3333333"
        assert history.rounds[0].findings[0].outdated is True

    def test_persistent_review_comment_is_a_round(self, bot_user):
        body = f"## PR Reviewer Guide 🔍\n\n{PRReviewIdentity.REGULAR.value}\n\nold summary"
        pr = _PR(issue_comments=[_issue_comment(body, _t(8), login=BOT)])
        history = _provider(pr).get_previous_review_rounds()
        assert [r.summary for r in history.rounds] == [body]
        assert history.author_comments == []

    def test_compare_failure_leaves_changed_files_unknown(self, bot_user):
        verdict = "s\n<!-- pr-agent-review-verdict: 1111111 -->"
        provider = _provider(_PR(reviews=[_review(1, verdict, "1111111", _t(9))]))
        provider.repo_obj.compare.side_effect = RuntimeError("force-pushed")
        assert provider.get_previous_review_rounds().changed_files_since_last_review is None

    def test_first_review_has_no_rounds(self, bot_user):
        pr = _PR(issue_comments=[_issue_comment("please look at the cache", _t(8))])
        history = _provider(pr).get_previous_review_rounds()
        assert history.rounds == []
        assert render_previous_rounds(history, 8000) == ""


def _history(num_rounds=1, body_len=50):
    rounds = [PreviousRound(submitted_at=_t(9 + i), commit_sha=f"{i}" * 8,
                            summary=f"summary {i}",
                            findings=[PreviousFinding(path=f"f{i}.py", body=f"finding {i} " + "x" * body_len,
                                                      line_start=1, line_end=3)])
              for i in range(num_rounds)]
    return PreviousReviewRounds(rounds=rounds, head_sha="9" * 10,
                                changed_files_since_last_review=["f0.py"])


class TestRendering:
    def test_timeline_is_chronological_with_header(self):
        history = _history(1)
        history.author_comments = [AuthorComment("Declined: by design.", _t(10)),
                                   AuthorComment("Before any review.", _t(8))]
        text = render_previous_rounds(history, 8000)
        assert text.startswith("Last reviewed commit: 00000000; the PR head is now 99999999.")
        assert "Files changed since that commit: `f0.py`." in text
        assert text.index("Review round on commit 00000000") < text.index("Declined: by design.")
        assert "`f0.py` lines 1-3" in text
        # Comments posted before the first review are not replies to it.
        assert "Before any review." not in text

    def test_same_head_says_no_new_commits(self):
        history = _history(1)
        history.head_sha = "0" * 8
        assert "(no new commits since that review)" in render_previous_rounds(history, 8000)

    def test_cap_keeps_newest_rounds(self):
        text = render_previous_rounds(_history(10, body_len=400), 1500)
        assert len(text) <= 1500
        assert "finding 9" in text
        assert "finding 0" not in text
        assert "older entries omitted for length" in text

    def test_single_huge_entry_is_clipped(self):
        text = render_previous_rounds(_history(1, body_len=50_000), 2000)
        assert 0 < len(text) <= 2000
        assert "finding 0" in text

    def test_zero_cap_and_bad_input_render_nothing(self):
        assert render_previous_rounds(_history(1), 0) == ""
        assert render_previous_rounds(None, 8000) == ""
        assert render_previous_rounds(MagicMock(), 8000) == ""

    def test_clean_comment_text_strips_markup(self):
        body = _finding_body("Use <code>x</code> here.")
        cleaned = clean_comment_text(body)
        assert "pr-agent-dedup" not in cleaned
        assert "<sub>" not in cleaned and "<code>" not in cleaned
        assert cleaned.startswith("[P2] **Edge case**")

    def test_code_and_generic_angle_brackets_survive_cleaning(self):
        body = ("<details><summary>x</summary>Use `<details>` here, return List<String>.\n\n"
                "```html\n<b>kept</b>\n```\n</details>")
        cleaned = clean_comment_text(body)
        assert "`<details>`" in cleaned
        assert "List<String>" in cleaned
        assert "<b>kept</b>" in cleaned
        assert "<summary>" not in cleaned

    def test_summary_boilerplate_is_dropped(self):
        history = _history(1)
        history.rounds[0].summary = ("## PR Reviewer Guide 🔍\n\nHere are some key observations to aid the "
                                     "review process:\n\n🧪 PR contains tests\n\n**Verdict:** blocking.")
        text = render_previous_rounds(history, 16000)
        assert "key observations" not in text and "PR contains tests" not in text
        assert "**Verdict:** blocking." in text

    @pytest.mark.parametrize("body,bare", [
        ("@achord-review review", True),
        ("/review", True),
        ("@achord-review", True),
        ("@achord-review 不修：这是有意的兼容处理", False),
        ("Fixed in abc123, please review", False),
    ])
    def test_bare_review_request(self, body, bare):
        assert is_bare_review_request(body) is bare


class _NoHistoryProvider:
    def __init__(self, supported=True, history=None, error=None):
        self.supported, self.history, self.error = supported, history, error
        self.calls = 0

    def is_supported(self, capability):
        return self.supported if capability == "get_issue_comments" else True

    def get_previous_review_rounds(self):
        self.calls += 1
        if self.error:
            raise self.error
        return self.history


class TestGating:
    def test_unsupported_provider_is_not_asked(self, max_chars):
        provider = _NoHistoryProvider(supported=False, history=_history(1))
        assert get_previous_rounds(provider) == ""
        assert provider.calls == 0

    def test_zero_cap_disables(self, max_chars):
        max_chars(0)
        provider = _NoHistoryProvider(history=_history(1))
        assert get_previous_rounds(provider) == ""
        assert provider.calls == 0

    @pytest.mark.parametrize("error", [NotImplementedError(), RuntimeError("API down")])
    def test_provider_errors_yield_empty(self, error, max_chars):
        assert get_previous_rounds(_NoHistoryProvider(error=error)) == ""

    def test_base_provider_default_has_no_history(self):
        assert GitProvider.get_previous_review_rounds(MagicMock()) is None

    def test_configured_cap_applies(self, max_chars):
        max_chars(600)
        text = get_previous_rounds(_NoHistoryProvider(history=_history(5, body_len=300)))
        assert 0 < len(text) <= 600


class TestPromptGating:
    @staticmethod
    def _render(previous_rounds):
        variables = {
            "extra_instructions": "", "repo_context": "", "skills_context": "",
            "related_files": "", "previous_rounds": previous_rounds,
            "require_can_be_split_review": False, "related_tickets": "",
            "require_estimate_contribution_time_cost": False, "require_score": False,
            "require_tests": True, "question_str": "", "require_security_review": True,
            "require_todo_scan": False, "require_estimate_effort_to_review": True,
            "num_max_findings": 3, "num_pr_files": 1, "is_ai_metadata": False,
            "require_severity": False, "require_suggested_fix": False,
        }
        template = get_settings().pr_review_prompt.system
        return Environment(undefined=StrictUndefined).from_string(template).render(variables)

    def test_block_absent_on_first_review(self):
        rendered = self._render("")
        assert "Earlier review rounds on this PR" not in rendered
        assert "Do not ask to undo" not in rendered

    def test_block_and_rules_present_on_re_review(self):
        rounds_text = render_previous_rounds(_history(1), 8000)
        rendered = self._render(rounds_text)
        assert "Earlier review rounds on this PR" in rendered
        assert rounds_text in rendered
        assert "explicitly declined with a reason" in rendered
        # An unaddressed finding must not vanish just because it is in the record.
        assert "still present in the code and that the author has neither fixed nor declined" in rendered
        assert "Do not ask to undo a change that an earlier round requested" in rendered
        assert "changed since the last reviewed commit" in rendered


class TestReviewerVars:
    @staticmethod
    def _reviewer(monkeypatch, history):
        from pr_agent.tools import pr_reviewer as pr_reviewer_module

        provider = MagicMock()
        provider.is_supported.return_value = True
        provider.get_languages.return_value = {}
        provider.get_files.return_value = []
        provider.get_pr_description.return_value = ("desc", [])
        provider.get_previous_review_rounds.return_value = history
        token_handler = MagicMock()
        monkeypatch.setattr(pr_reviewer_module, "get_git_provider_with_context", lambda pr_url: provider)
        monkeypatch.setattr(pr_reviewer_module, "get_main_pr_language", lambda languages, files: "Python")
        monkeypatch.setattr(pr_reviewer_module, "TokenHandler", token_handler)
        reviewer = pr_reviewer_module.PRReviewer(
            "https://example/pr/1", ai_handler=lambda: SimpleNamespace(main_pr_language=None))
        return reviewer, token_handler

    def test_previous_rounds_reach_the_prompt_vars_before_token_counting(self, monkeypatch):
        reviewer, token_handler = self._reviewer(monkeypatch, _history(1))
        assert "Review round on commit 00000000" in reviewer.vars["previous_rounds"]
        # Counted against the prompt budget: TokenHandler sees the same vars.
        assert token_handler.call_args.args[1]["previous_rounds"] == reviewer.vars["previous_rounds"]

    def test_provider_without_history_gives_empty_string(self, monkeypatch):
        reviewer, _ = self._reviewer(monkeypatch, None)
        assert reviewer.vars["previous_rounds"] == ""

"""Memory of earlier review rounds on the same PR, for the reviewer prompt.

Every /review used to be judged fresh, so a re-review had no record of what earlier
rounds asked for or of what the author answered. It could re-raise a finding the author
had declined with a reason, or ask to undo a change that an earlier round requested.

A provider that can read its own past reviews returns them as PreviousReviewRounds
(see GitProvider.get_previous_review_rounds). This module renders that record as a
bounded block of text for the `previous_rounds` prompt variable. The newest entries are
kept when the record does not fit.
"""

from __future__ import annotations

import datetime
import html
import re
from dataclasses import dataclass, field
from typing import Optional

from pr_agent.config_loader import get_settings
from pr_agent.log import get_logger

DEFAULT_MAX_CHARS = 16000
# One entry may take at most this share of the budget, so a single long summary cannot
# push every other round out.
_ENTRY_SHARE = 3
# The "where the last review stood" header may take at most this share of the budget.
_HEADER_SHARE = 4
# Room kept for the "(N older entries omitted for length.)" line and its newline.
_NOTICE_RESERVE = 48
# The record may take at most this share of the model's input window, whatever the character
# cap, so the diff, which the review cannot do without, keeps the rest.
_MODEL_WINDOW_SHARE = 4

_USAGE_GUIDE_RE = re.compile(r"<details>\s*<summary>(?:(?!</summary>).)*Tool usage guide.*?</details>",
                             re.DOTALL | re.IGNORECASE)
# The tag patterns stop at the next "<", so an unclosed tag costs a scan to the next tag, not
# to the end of the text: repeated unclosed tags stay linear.
# The whole tag is matched first and its alt text read from that match alone, so a tag with
# many alt candidates and no closing ">" is scanned once, not once per candidate.
_IMG_TAG_RE = re.compile(r"<img\b[^<>]*>", re.IGNORECASE)
_ALT_ATTR_RE = re.compile(r"\balt=\"([^\"<>]*)\"", re.IGNORECASE)
_BREAK_RE = re.compile(r"<br\s*/?>|</(?:p|tr|li|h\d|details|summary|table)>", re.IGNORECASE)
# Only the layout tags review comments are built from: a bare "<...>" in prose (List<String>)
# is content, not markup.
# The tag name must end at whitespace, "/" or ">", as in HTML: Result<A, B> is a type. A
# generic whose one-letter parameter is followed by a space (Foo<B extends X>) still reads
# as a tag: that ambiguity remains.
_TAG_RE = re.compile(r"</?(?:a|b|strong|em|i|sub|sup|span|div|p|br|hr|img|details|summary|table|thead|tbody|"
                     r"tr|td|th|ul|ol|li|h[1-6]|code|pre|blockquote)(?=[\s/>])[^<>]*>", re.IGNORECASE)
# A line that opens or closes a fenced code block. Matched one line at a time, so a long
# unmatched fence costs one pass, never a rescan.
_FENCE_LINE_RE = re.compile(r"[ \t]*(`{3,}|~{3,})(.*)")
# Characters that end a line somewhere: a value embedded in a heading must not contain one,
# or it could start a line of its own.
_LINE_BREAKS_RE = re.compile(r"[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]")
# Lines every review summary carries; they say nothing about this PR.
# Lines every summary carries, compared whole once emoji, markup and punctuation are gone, so
# a finding that merely contains one of these phrases is kept.
_SUMMARY_BOILERPLATE = ("PR Reviewer Guide", "Here are some key observations to aid the review process",
                        "PR contains tests", "No relevant tests", "No security concerns identified")
_TITLE_RE = re.compile(r"\*\*([^*\n]{1,300})\*\*")
_MENTION_OR_COMMAND_RE = re.compile(r"(?:^|(?<=\s))(?:@[\w.\-\[\]]+|/\w[\w\-]*)")
# What remains of a comment that only asked for a review, once mentions and slash commands
# are gone. Such a comment carries no reasoning for the reviewer to weigh.
_BARE_REQUEST_WORDS = {"", "review", "re review", "rereview", "please review", "review please",
                       "review again", "please", "again", "ptal"}


@dataclass
class PreviousFinding:
    """One finding an earlier round posted as an inline comment."""
    path: str
    body: str
    line_start: Optional[int] = None
    line_end: Optional[int] = None
    # The code under the comment has changed since it was posted.
    outdated: bool = False


@dataclass
class PreviousRound:
    """One earlier review: its summary and the inline findings that came with it."""
    submitted_at: Optional[datetime.datetime] = None
    commit_sha: str = ""
    summary: str = ""
    findings: list = field(default_factory=list)
    # When the round was first posted, if earlier than submitted_at: a summary edited in place
    # sits in the timeline at its last edit, but the review it records began at its creation.
    created_at: Optional[datetime.datetime] = None

    @property
    def started_at(self) -> datetime.datetime:
        return min(as_utc(self.submitted_at), as_utc(self.created_at or self.submitted_at))


@dataclass
class AuthorComment:
    """A top-level comment the PR author posted after the first review."""
    body: str
    created_at: Optional[datetime.datetime] = None


@dataclass
class AuthorReply:
    """The PR author's reply in the thread of an earlier inline finding.

    A reply is its own entry in the timeline, not part of its finding's round: the newest
    answer to an old finding must survive when the budget drops that old round. It names
    its finding so it still reads on its own.
    """
    body: str
    created_at: Optional[datetime.datetime] = None
    finding: Optional[PreviousFinding] = None


@dataclass
class PreviousReviewRounds:
    rounds: list = field(default_factory=list)
    author_comments: list = field(default_factory=list)
    author_replies: list = field(default_factory=list)
    head_sha: str = ""
    # None when unknown: no earlier commit, the provider could not compare, or history was
    # rewritten so the last reviewed commit is no longer an ancestor of the head.
    changed_files_since_last_review: Optional[list] = None
    # True when this bot posts under the PR author's own account (a personal token on the
    # author's PR): comments from that account without a bot marker may then be tool output.
    author_is_bot: bool = False

    @property
    def last_reviewed_sha(self) -> str:
        """The commit the latest round reviewed, or "" when that round names none.

        An older round's commit is never substituted: changes since it would include code
        the latest round already reviewed.
        """
        if not self.rounds:
            return ""
        latest = max(self.rounds, key=lambda review_round: as_utc(review_round.submitted_at))
        return latest.commit_sha or ""


def as_utc(value) -> datetime.datetime:
    """Comparable UTC time; a missing time sorts first."""
    if not isinstance(value, datetime.datetime):
        return datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=datetime.timezone.utc)
    return value.astimezone(datetime.timezone.utc)


def _format_time(value) -> str:
    if not isinstance(value, datetime.datetime):
        return "unknown time"
    return as_utc(value).strftime("%Y-%m-%d %H:%M UTC")


def _short_sha(sha: str) -> str:
    return (sha or "")[:8]


def _clean_markup(text: str) -> str:
    text = _IMG_TAG_RE.sub(_image_alt_text, text)
    text = _BREAK_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    return html.unescape(text).replace("\u00a0", " ")


def _backtick_runs(line: str) -> dict:
    """Start positions of every backtick run in a line, keyed by the run's length."""
    runs, position, length = {}, 0, len(line)
    while True:
        position = line.find("`", position)
        if position == -1:
            return runs
        end = position
        while end < length and line[end] == "`":
            end += 1
        runs.setdefault(end - position, []).append(position)
        position = end


def _visible_pieces(text: str) -> list:
    """Split text into what a Markdown reader sees: ("code", piece) and ("prose", piece).

    One pass, line by line, keeping three states the way CommonMark does:
    - a fenced block opens at the start of a line outside a hidden comment, and closes on a
      line of the same character, at least as long, with nothing after it; unclosed, it runs
      to the end;
    - a hidden HTML comment opens at a "<!--" that has a "-->" somewhere after it, and drops
      everything up to that "-->" - fences inside it included; an unclosed "<!--" is text;
    - an inline code span opens at a backtick run and closes at the next run of the same
      length on that line; without one, the backticks are text.
    A comment inside a fenced block or a code span is code, shown as written. Each search
    resumes past what it scanned, so the work stays linear in the text.
    """
    pieces = []
    last_close = text.rfind("-->")
    fence, in_comment, offset = None, False, 0
    for line in text.split("\n"):
        line_start, offset = offset, offset + len(line) + 1
        if fence is not None:
            pieces.append(("code", line + "\n"))
            match = _FENCE_LINE_RE.fullmatch(line)
            if (match and not match.group(2).strip() and match.group(1)[0] == fence[0]
                    and len(match.group(1)) >= len(fence)):
                fence = None
            continue
        if not in_comment:
            match = _FENCE_LINE_RE.fullmatch(line)
            if match and not (match.group(1)[0] == "`" and "`" in match.group(2)):
                fence = match.group(1)
                pieces.append(("code", line + "\n"))
                continue
        runs, used = None, {}
        position, start, length = 0, 0, len(line)
        while position < length:
            if in_comment:
                close = line.find("-->", position)
                if close == -1:
                    start = length
                    break
                in_comment = False
                position = start = close + 3
                continue
            char = line[position]
            if char == "`" and _escaped(line, position, start):
                # A backslash-escaped backtick is a literal one and opens no code span.
                position += 1
                continue
            if char == "`":
                if runs is None:
                    runs = _backtick_runs(line)
                run_end = position
                while run_end < length and line[run_end] == "`":
                    run_end += 1
                run = run_end - position
                starts = runs.get(run, [])
                index = used.get(run, 0)
                while index < len(starts) and starts[index] < run_end:
                    index += 1
                used[run] = index
                if index < len(starts):
                    close_end = starts[index] + run
                    used[run] = index + 1
                    pieces.append(("prose", line[start:position]))
                    pieces.append(("code", line[position:close_end]))
                    position = start = close_end
                else:
                    position = run_end
                continue
            if char == "<" and line.startswith("<!--", position) and line_start + position + 4 <= last_close:
                pieces.append(("prose", line[start:position]))
                in_comment = True
                position = start = position + 4
                continue
            position += 1
        if not in_comment:
            pieces.append(("prose", line[start:] + "\n"))
    return pieces


def _image_alt_text(match: re.Match) -> str:
    alt = _ALT_ATTR_RE.search(match.group(0))
    return f"[{alt.group(1)}]" if alt and alt.group(1) else ""


def _escaped(line: str, position: int, start: int) -> bool:
    """True when the character at `position` follows an odd run of backslashes after `start`."""
    count = 0
    while position - count - 1 >= start and line[position - count - 1] == "\\":
        count += 1
    return count % 2 == 1


def _collapse_blank_lines(text: str) -> str:
    lines, blank = [], False
    for line in text.split("\n"):
        line = line.rstrip()
        if not line:
            if not blank and lines:
                lines.append("")
            blank = True
            continue
        lines.append(line)
        blank = False
    return "\n".join(lines).strip()


def clean_comment_text(body: str) -> str:
    """Reduce a posted comment to the text a reader sees: no hidden comments or layout tags.

    Code is left exactly as written, so an HTML comment, tag or entity shown inside inline
    code or a fenced block keeps its meaning; a hidden HTML comment is dropped whole, fenced
    examples inside it included. Line endings are normalised first, so CRLF text reads the same.
    """
    text = (body or "").replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(piece if kind == "code" else _clean_markup(piece) for kind, piece in _visible_pieces(text))
    return _collapse_blank_lines(text)


def single_line(value) -> str:
    """A value fit to embed in a heading: any line break is shown escaped, never acted on."""
    return _LINE_BREAKS_RE.sub(lambda m: repr(m.group(0))[1:-1], str(value or ""))


def _summary_text(body: str) -> str:
    """A review summary without its usage guide and the lines every summary carries.

    Only the bot's own summaries go through here: the usage guide is a block it appends.
    """
    body = body or ""
    if "Tool usage guide" in body:
        body = _USAGE_GUIDE_RE.sub("", body)
    boilerplate = {_normalized_words(phrase) for phrase in _SUMMARY_BOILERPLATE}
    lines = [line for line in clean_comment_text(body).split("\n")
             if _normalized_words(line) not in boilerplate]
    return _collapse_blank_lines("\n".join(lines))


def _normalized_words(text: str) -> str:
    return re.sub(r"[\W_]+", " ", text).strip().lower()


def is_bare_review_request(body: str) -> bool:
    """True for a comment that only asks for a review and explains nothing."""
    text = _MENTION_OR_COMMAND_RE.sub(" ", clean_comment_text(body))
    words = re.sub(r"[\W_]+", " ", text).strip().lower()
    return words in _BARE_REQUEST_WORDS


def looks_like_bot_output(body: str) -> bool:
    """True for a comment that carries a PR-Agent marker or opens with a PR-Agent heading.

    Used only when this bot posts under the PR author's own account, where the login cannot
    tell the two apart. Short bot messages with neither (progress notes, errors, inline
    /ask_line answers) still cannot be recognised; the rendered record says so.
    """
    if not isinstance(body, str):
        return False
    if "<!-- pr-agent" in body:
        return True
    from pr_agent.algo.utils import (
        PRCodeSuggestionsHeader,
        PRReviewHeader,
        format_pr_code_suggestions_header,
        format_pr_questions_header,
        format_pr_review_header,
    )
    headings = (
        format_pr_review_header(), format_pr_review_header(incremental=True),
        PRReviewHeader.REGULAR.value, PRReviewHeader.INCREMENTAL.value,
        format_pr_code_suggestions_header(), PRCodeSuggestionsHeader.SUMMARY.value,
        format_pr_questions_header(escape_markdown=True), format_pr_questions_header(escape_markdown=False),
    )
    return body.lstrip().startswith(headings)


def _clip(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    return text[:max(0, limit - 1)].rstrip() + "\u2026"


def _indent(text: str, prefix: str = "  ") -> str:
    return "\n".join(prefix + line if line else line for line in text.splitlines())


def _location(finding: PreviousFinding) -> str:
    if not finding.path:
        return "(no location)"
    path = single_line(finding.path)
    if finding.line_start and finding.line_end and finding.line_end != finding.line_start:
        return f"`{path}` lines {single_line(finding.line_start)}-{single_line(finding.line_end)}"
    if finding.line_start or finding.line_end:
        return f"`{path}` line {single_line(finding.line_start or finding.line_end)}"
    return f"`{path}`"


def _finding_title(finding: PreviousFinding) -> str:
    text = clean_comment_text(finding.body)
    match = _TITLE_RE.search(text)
    title = match.group(1) if match else (text.splitlines() or [""])[0]
    return _clip(single_line(title.strip()), 120)


def _render_round(review_round: PreviousRound, entry_limit: int) -> str:
    sha = _short_sha(review_round.commit_sha)
    head = f"- [{_format_time(review_round.submitted_at)}] Review round"
    head += f" on commit {sha}:" if sha else ":"
    parts = [head]
    per_part = max(200, entry_limit // max(1, len(review_round.findings) + 1))
    for finding in review_round.findings:
        state = " (code there has changed since)" if finding.outdated else ""
        parts.append(f"  - Finding on {_location(finding)}{state}:")
        parts.append(_indent(_clip(clean_comment_text(finding.body), per_part), "    "))
    summary = _summary_text(review_round.summary)
    if summary:
        parts.append("  - Review summary:")
        parts.append(_indent(_clip(summary, per_part), "    "))
    return _clip("\n".join(parts), entry_limit)


def _entry(head: str, body: str, limit: int) -> str:
    """One timeline entry of at most `limit` characters: a heading and its indented body.

    The heading takes at most half, so the body always keeps room; the body is clipped after
    indenting, so the indentation of a many-line body cannot push the entry past its limit.
    Every body line is indented, so text quoted from the PR cannot pose as an entry heading
    or as the block's ====== boundary.
    """
    head = _clip(head, max(1, limit // 2))
    body = _indent(clean_comment_text(body))
    room = limit - len(head) - 1
    if not body or room < 4:
        return head
    return f"{head}\n{_clip(body, room)}"


def _render_author_comment(comment: AuthorComment, entry_limit: int) -> str:
    return _entry(f"- [{_format_time(comment.created_at)}] PR author commented:", comment.body, entry_limit)


def _render_author_reply(reply: AuthorReply, entry_limit: int) -> str:
    head = f"- [{_format_time(reply.created_at)}] PR author replied to the finding"
    if reply.finding is not None:
        head += f" \"{_finding_title(reply.finding)}\" on {_location(reply.finding)}"
    return _entry(head + ":", reply.body, entry_limit)


def _render_header(history: PreviousReviewRounds, limit: int) -> str:
    """Where the last review stood, in at most `limit` characters.

    It always says whether the code changed since the last review is known, so the model
    never has to infer a baseline from silence. The changed-file list is cut to fit, so it
    can never crowd the history out; a cut list says how many files it leaves out.
    """
    lines = []
    last_sha = history.last_reviewed_sha
    if not last_sha:
        lines.append("The last reviewed commit is not known, so neither is the code changed since then.")
    elif history.head_sha and history.head_sha == last_sha:
        lines.append(f"Last reviewed commit: {_short_sha(last_sha)} (no new commits since that review).")
    else:
        line = f"Last reviewed commit: {_short_sha(last_sha)}"
        if history.head_sha:
            line += f"; the PR head is now {_short_sha(history.head_sha)}"
        lines.append(line + ".")
        changed = history.changed_files_since_last_review
        if changed is None or not history.head_sha:
            lines.append("The files changed since that commit are not known.")
        elif not changed:
            lines.append("No files changed since that commit.")
        else:
            used = sum(len(line) + 1 for line in lines)
            prefix, shown = "Files changed since that commit: ", []
            for index, path in enumerate(changed):
                rest = len(changed) - index - 1
                candidate = ", ".join(shown + [f"`{single_line(path)}`"])
                tail = f" and {rest} more (not named here)." if rest else "."
                if used + len(prefix) + len(candidate) + len(tail) > limit:
                    break
                shown.append(f"`{single_line(path)}`")
            rest = len(changed) - len(shown)
            if not shown:
                listed = f"{len(changed)} files (not named here)"
            elif rest:
                listed = ", ".join(shown) + f" and {rest} more (not named here)"
            else:
                listed = ", ".join(shown)
            lines.append(f"{prefix}{listed}.")
    if history.author_is_bot:
        lines.append("This bot posts under the PR author's account here, so an entry credited to the "
                     "PR author may be output of this bot's other tools.")
    if len("\n".join(lines)) > limit and len(lines) > 1 and lines[1].startswith("Files changed"):
        # A cut-off list could read as complete: name no files rather than some.
        lines[1] = "The files changed since that commit are not named here."
    # Whole lines only: a line cut short could say less than it seems to. A dropped line
    # leaves the baseline unstated, which the prompt treats as unknown.
    header = _clip(lines[0], limit)
    for line in lines[1:]:
        if len(header) + 1 + len(line) <= limit:
            header += "\n" + line
    return header


def render_previous_rounds(history: Optional[PreviousReviewRounds], max_chars: int) -> str:
    """Render earlier rounds as text of at most max_chars characters, or "" if there are none.

    The entries are listed oldest first. When they do not fit, the oldest are dropped,
    since the latest rounds describe the code as it stands. The header and the omission
    notice have space set aside up front, so neither can cut into the newest entry.
    """
    if not isinstance(history, PreviousReviewRounds) or not history.rounds or max_chars <= 0:
        return ""

    header = _render_header(history, max_chars // _HEADER_SHARE)

    first_review = min(review_round.started_at for review_round in history.rounds)
    events = [(as_utc(review_round.submitted_at), 0, review_round) for review_round in history.rounds]
    events += [(as_utc(item.created_at), 1, item)
               for item in list(history.author_comments) + list(history.author_replies)
               if as_utc(item.created_at) >= first_review]
    events.sort(key=lambda event: (event[0], event[1]))

    budget = max_chars - (len(header) + 2 if header else 0)
    if len(events) > 1:
        budget -= min(_NOTICE_RESERVE, budget // 2)
    entry_limit = max(1, max_chars // _ENTRY_SHARE)
    kept = []
    for _, _, event in reversed(events):
        if isinstance(event, PreviousRound):
            text = _render_round(event, entry_limit)
        elif isinstance(event, AuthorReply):
            text = _render_author_reply(event, entry_limit)
        else:
            text = _render_author_comment(event, entry_limit)
        if kept and len(text) + 1 > budget:
            break
        text = _clip(text, budget)
        if not text:
            break
        kept.append(text)
        budget -= len(text) + 1

    if not kept:
        return ""
    omitted = len(events) - len(kept)
    body = "\n".join(reversed(kept))
    rendered = f"{header}\n\n{body}" if header else body
    if omitted:
        notice = f"({omitted} older entr{'y' if omitted == 1 else 'ies'} omitted for length.)\n"
        with_notice = f"{header}\n\n{notice}{body}" if header else f"{notice}{body}"
        # Said only when it fits: it never displaces the history it summarises.
        if len(with_notice) <= max_chars:
            rendered = with_notice
    return _clip(rendered, max_chars)


def _smallest_model_window() -> int:
    """The smallest input window among the review model and its fallbacks.

    The record is rendered once, before any model is tried, so it must fit whichever model
    ends up answering. A fallback whose window is unknown cannot be called either, so it is
    skipped; with no known window at all this raises and the record is left out.
    """
    from pr_agent.algo.pr_processing import _get_all_models
    from pr_agent.algo.utils import ModelType, get_max_tokens

    windows = []
    for model in _get_all_models(ModelType.REGULAR):
        try:
            windows.append(get_max_tokens(model))
        except Exception:
            continue
    if not windows:
        raise ValueError("no review model has a known input window")
    return min(windows)


def _render_within_model_window(history, max_chars: int) -> str:
    """Render within max_chars and within the model-window share, shrinking the cap to fit.

    Characters are a poor proxy for tokens (logs, non-Latin text), so the rendered text is
    measured and, if it is over, rendered again at a proportionally smaller cap.
    """
    from pr_agent.algo.token_handler import TokenEncoder

    token_cap = _smallest_model_window() // _MODEL_WINDOW_SHARE
    encoder = TokenEncoder.get_token_encoder()
    text = render_previous_rounds(history, max_chars)
    for _ in range(8):
        if not text:
            return ""
        tokens = len(encoder.encode(text))
        if tokens <= token_cap:
            return text
        max_chars = min(len(text) - 1, int(len(text) * token_cap / tokens * 0.9))
        text = render_previous_rounds(history, max_chars)
    get_logger().info("Earlier review rounds do not fit the model window; reviewing without them")
    return ""


def get_previous_rounds(git_provider) -> str:
    """The `previous_rounds` prompt variable: earlier rounds on this PR, or "".

    Never raises: memory of earlier rounds improves a review but must not block one.
    """
    try:
        max_chars = int(get_settings().pr_reviewer.get("previous_rounds_max_chars", DEFAULT_MAX_CHARS))
    except (TypeError, ValueError, OverflowError):
        max_chars = DEFAULT_MAX_CHARS
    if max_chars <= 0:
        return ""
    # The system prompt's rules refer to a record carried in the user prompt. A customised
    # user template without that slot would leave the rules pointing at nothing, so the
    # feature stays off for it.
    if "previous_rounds" not in (get_settings().get("pr_review_prompt.user", "") or ""):
        get_logger().info("The review user prompt has no previous_rounds slot; reviewing without earlier rounds")
        return ""
    try:
        # The record is made of PR comments: a provider that cannot read them has none.
        if not git_provider.is_supported("get_issue_comments"):
            return ""
        history = git_provider.get_previous_review_rounds()
    except NotImplementedError:
        return ""
    except Exception as e:
        get_logger().warning(f"Failed to read earlier review rounds, reviewing without them, error: {e}")
        return ""
    try:
        return _render_within_model_window(history, max_chars)
    except Exception as e:
        get_logger().warning(f"Failed to render earlier review rounds, reviewing without them, error: {e}")
        return ""

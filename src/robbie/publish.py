"""The only write surface robbie's reviews get.

One review or one comment, plus the needs-work label. No approve, no merge, no
close, no arbitrary API, no body from the caller's argv. The model never reaches
this module — it emits text, and this publishes it, so the comment and the label
are deterministic rather than something a model has to remember to do.

`needs-work` submits a real review, which clears the reviewer's pending request
and parks the PR out of their queue until the author re-requests. `comment` does
not: the author gets the findings and the label, and the PR stays in the queue.
That is why comment posts its inline notes one at a time instead of as a review.

Nothing here asks GitHub whether it already posted something — that costs a full
paginated read of every comment on the PR. The caller records a one-shot key
instead, so a comment deleted by hand is not reposted.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import quote

from robbie import branding
from robbie.anchor import Anchored, anchor, commentable
from robbie.config import RepoConfig
from robbie.db import Db
from robbie.github import GhError, IssueMeta, PrMeta, gh, gh_json

logger = logging.getLogger(__name__)

MAX_BYTES = 60_000  # GitHub caps comment bodies at 65536


def posted_key(kind: str, repo: RepoConfig, meta: PrMeta) -> str:
    """One post of `kind` per commit, recorded by the caller. Next to the body
    markers so the two cannot drift."""
    return f"posted:{kind}:{repo.slug}:{meta.number}:{meta.head_sha}"


@dataclass(frozen=True)
class PublishResult:
    posted: bool
    detail: str
    inline: int = 0
    url: str | None = None


async def once_per(
    db: Db, key: str, post: Callable[[], Awaitable[PublishResult]], *, quiet: bool
) -> PublishResult | None:
    """Post something at most once per key. None means it already went out.

    A quiet pass must neither read the key as spent nor spend it: the first hides
    what the run would have done, the second retires a note the author is owed.
    Only a call that reached GitHub records anything, which keeps a failed post
    retryable.
    """
    if not quiet and db.notice_seen(key):
        return None
    result = await post()
    if result.posted:
        db.notice_once(key)
    return result


async def diff_lines(repo: str, pr: int) -> dict[str, set[int]]:
    """Map each changed file to the RIGHT-side lines a comment can attach to."""
    raw = await gh(
        "api", f"repos/{repo}/pulls/{pr}/files", "--paginate",
        "--jq", ".[] | {filename, patch}",
    )
    out: dict[str, set[int]] = {}
    for row in raw.splitlines():
        if not row.strip():
            continue
        entry = json.loads(row)
        out[entry["filename"]] = commentable(entry.get("patch") or "")
    return out


async def publish_review(
    verdict: str,
    repo: RepoConfig,
    meta: PrMeta,
    *,
    body: str,
    findings: list[dict],
    dry_run: bool = False,
    self_login: str | None = None,
) -> PublishResult:
    """Post a needs-work review or a plain comment, then set the label."""
    if verdict not in {"needs-work", "comment"}:
        raise ValueError(f"publish_review does not handle verdict {verdict!r}")
    if not body.strip():
        return PublishResult(False, "summary body was empty; posting nothing")

    # GitHub rejects REQUEST_CHANGES on a PR the token's own user authored, so
    # the findings go out as a comment rather than being lost. The label still
    # goes on, which is what actually holds the next pass.
    own_pr = bool(self_login) and meta.author == self_login
    as_review = verdict == "needs-work" and not own_pr
    if own_pr and verdict == "needs-work":
        body = (
            f"{body.rstrip()}\n\n<sub>Posted as a comment rather than a "
            "changes-requested review: GitHub does not allow requesting changes on "
            "your own pull request.</sub>"
        )

    # for a human reading the PR; what stops a second post is the caller's key
    marker = f"<!-- robbie-review sha={meta.head_sha} -->"
    anchored = anchor(
        findings, await diff_lines(repo.slug, meta.number), inline_min=repo.inline_min_severity
    )
    full = _assemble(marker, repo.needs_work_label, body, anchored)

    if dry_run:
        logger.info(
            "DRY %s on %s#%s (%d bytes, %d inline) + label %r\n%s",
            verdict, repo.slug, meta.number, len(full.encode()),
            len(anchored.comments), repo.needs_work_label, full,
        )
        return PublishResult(False, "dry run", inline=len(anchored.comments))

    # a review carries its comments in one payload, so they all land or none do;
    # posted one at a time they land one at a time, and `inline` has to say so
    posted = len(anchored.comments)
    if as_review:
        payload = json.dumps({
            "body": full,
            "event": "REQUEST_CHANGES",
            "commit_id": meta.head_sha,
            "comments": anchored.comments,
        })
        url = (await gh(
            "api", f"repos/{repo.slug}/pulls/{meta.number}/reviews",
            "--input", "-", "--jq", ".html_url", stdin=payload,
        )).strip()
    else:
        url = (await gh(
            "api", f"repos/{repo.slug}/issues/{meta.number}/comments",
            "--input", "-", "--jq", ".html_url",
            stdin=json.dumps({"body": full}),
        )).strip()
        posted = 0
        for comment in anchored.comments:
            try:
                await gh(
                    "api", f"repos/{repo.slug}/pulls/{meta.number}/comments",
                    "--input", "-", "--jq", ".html_url",
                    stdin=json.dumps({**comment, "commit_id": meta.head_sha}),
                )
            except GhError as ex:
                logger.warning(
                    "inline comment failed %s:%s — %s", comment["path"], comment["line"], ex
                )
                continue
            posted += 1

    await _set_label(repo, meta.number, add=True)
    verb = "requested changes" if as_review else "commented"
    missed = len(anchored.comments) - posted
    return PublishResult(
        True,
        f"{verb} + {posted} inline"
        + (f" ({missed} rejected)" if missed else "")
        + (f" + {anchored.folded_count} folded" if anchored.folded_count else "")
        + f" + set {repo.needs_work_label!r}",
        inline=posted,
        url=url or None,
    )


async def publish_walkthrough(
    repo: RepoConfig, meta: PrMeta, *, body: str, dry_run: bool = False
) -> PublishResult:
    """Post the summary of a review that found nothing blocking.

    Deliberately NOT `publish_review` with a third verdict. That function sets the
    needs-work label on its way out and prints a footer telling the author to take
    the label off for another pass — both exactly wrong here, where the label was
    just cleared and there is nothing to come back for. It also opens inline
    threads, and an `ok` must not: the reply sweep skips a PR whose row says no
    thread was opened, so a thread on a clean pass would hold the next one forever.

    A plain comment, no label, no threads.
    """
    if not body.strip():
        return PublishResult(False, "no walkthrough body; posting nothing")
    marker = f"<!-- robbie-walkthrough sha={meta.head_sha} -->"
    full = _truncate("\n".join([marker, f"{branding.signature()}\n", body.rstrip()]))
    if dry_run:
        logger.info(
            "DRY walkthrough on %s#%s (%d bytes)\n%s",
            repo.slug, meta.number, len(full.encode()), full,
        )
        return PublishResult(False, "dry run")
    url = (await gh(
        "api", f"repos/{repo.slug}/issues/{meta.number}/comments",
        "--input", "-", "--jq", ".html_url",
        stdin=json.dumps({"body": full}),
    )).strip()
    return PublishResult(True, "posted the walkthrough", url=url or None)


DISMISS_MESSAGE = (
    "Superseded by a later pass on a newer commit that found nothing blocking. "
    "Retracting this so it stops holding the PR; the approval itself is not mine to give."
)


async def dismiss_own_rejection(node_id: str, *, dry_run: bool = False) -> PublishResult:
    """Retract our own changes-requested review.

    An `ok` clears the label but leaves the earlier REQUEST_CHANGES standing, so
    GitHub keeps reporting `reviewDecision: CHANGES_REQUESTED` and every consumer
    reads the PR as blocked by us — long after we said it was fine. A dismissal
    retracts the veto without approving anything, which is the distinction that
    matters: robbie is not the human sign-off.
    """
    if not node_id:
        return PublishResult(False, "no standing rejection of ours")
    if dry_run:
        return PublishResult(False, f"dry run: would dismiss {node_id}")
    await gh(
        "api", "graphql", "-f",
        "query=mutation($id:ID!,$m:String!){dismissPullRequestReview("
        "input:{pullRequestReviewId:$id,message:$m}){clientMutationId}}",
        "-f", f"id={node_id}", "-f", f"m={DISMISS_MESSAGE}",
    )
    return PublishResult(True, "dismissed my own changes-requested")


async def resolve_thread(node_id: str, *, dry_run: bool = False) -> PublishResult:
    """Close a thread the reviewer conceded. No text: the concession is the act."""
    if not node_id:
        return PublishResult(False, "no thread id")
    if dry_run:
        return PublishResult(False, f"dry run: would resolve {node_id}")
    await gh(
        "api", "graphql", "-f",
        "query=mutation($id:ID!){resolveReviewThread(input:{threadId:$id})"
        "{thread{isResolved}}}",
        "-f", f"id={node_id}",
    )
    return PublishResult(True, "resolved")


async def reply_to_thread(
    repo: RepoConfig, pr: int, comment_id: int, body: str, *, dry_run: bool = False
) -> PublishResult:
    if not body.strip():
        return PublishResult(False, "empty reply")
    full = f"{body.rstrip()}\n\n{branding.signature_sub()}"
    if dry_run:
        logger.info("DRY reply on %s#%s thread %s:\n%s", repo.slug, pr, comment_id, full)
        return PublishResult(False, "dry run")
    url = (await gh(
        "api", f"repos/{repo.slug}/pulls/{pr}/comments/{comment_id}/replies",
        "--input", "-", "--jq", ".html_url", stdin=json.dumps({"body": full}),
    )).strip()
    return PublishResult(True, "replied", url=url or None)


async def clear_needs_work(repo: RepoConfig, pr: int, *, dry_run: bool = False) -> PublishResult:
    labels = await gh_json(
        "pr", "view", str(pr), "--repo", repo.slug, "--json", "labels",
        "--jq", "[.labels[].name]",
    )
    if repo.needs_work_label not in (labels or []):
        return PublishResult(False, "no needs-work label to clear")
    if dry_run:
        return PublishResult(False, "dry run: would clear the needs-work label")
    await _set_label(repo, pr, add=False)
    return PublishResult(True, f"cleared {repo.needs_work_label!r}")


async def post_ci_note(
    repo: RepoConfig, meta: PrMeta, checks: tuple[str, ...], *, dry_run: bool = False
) -> PublishResult:
    """Not a review: no label, no review event, so the pending request stays."""
    # its own marker — sharing the review one would make the real review skip later
    marker = f"<!-- robbie-ci-red sha={meta.head_sha} -->"
    what = "CI is red on this commit"
    if checks:
        what += " (`" + "`, `".join(checks) + "`)"
    body = (
        f"{marker}\n{branding.signature()}\n\n{what}, so I'm holding my review — too much of what "
        "I'd say tends to change once the build is green. Push a fix and I'll pick it up "
        "on my next pass; no need to re-request the review."
    )
    if dry_run:
        logger.info("DRY CI note on %s#%s:\n%s", repo.slug, meta.number, body)
        return PublishResult(False, "dry run")
    await gh(
        "api", f"repos/{repo.slug}/issues/{meta.number}/comments",
        "--input", "-", "--jq", ".html_url", stdin=json.dumps({"body": body}),
    )
    return PublishResult(True, f"posted the CI note ({', '.join(checks) or 'red'})")


async def report_red_build(
    repo: RepoConfig, meta: PrMeta, checks: tuple[str, ...], *, dry_run: bool = False
) -> PublishResult:
    """The build robbie's approval paid for came back red. No label and no review
    event: the approval was about the code as read. One per commit."""
    marker = f"<!-- robbie-approved-red sha={meta.head_sha} -->"
    what = "`" + "`, `".join(checks) + "`" if checks else "CI"
    body = (
        f"{marker}\n{branding.signature()}\n\nI read this as ready and asked for a build, and "
        f"{what} came back red on {meta.head_sha[:8]}. Nothing I found is blocking, so "
        "this is the build's news rather than mine — worth a look before a human "
        "spends time on it. Push a fix and the next pass picks it up; no need to "
        "re-request the review."
    )
    if dry_run:
        logger.info("DRY red-build note on %s#%s:\n%s", repo.slug, meta.number, body)
        return PublishResult(False, "dry run")
    await gh(
        "api", f"repos/{repo.slug}/issues/{meta.number}/comments",
        "--input", "-", "--jq", ".html_url", stdin=json.dumps({"body": body}),
    )
    return PublishResult(True, f"reported the red build ({', '.join(checks) or 'red'})")


async def post_approval(
    repo: RepoConfig, meta: PrMeta, *, dry_run: bool = False
) -> PublishResult:
    """Say on the PR that the pre-review passed. A comment, not an APPROVE review:
    the sign-off is a human's, and this only hands the PR over to one."""
    marker = f"<!-- robbie-approved sha={meta.head_sha} -->"
    body = (
        f"{marker}\n{branding.signature()}\n\n✅ **Approved for human review.** I found "
        f"nothing blocking on {meta.head_sha[:8]}; the final review and the merge are "
        "still a human's call."
    )
    if dry_run:
        logger.info("DRY approval note on %s#%s:\n%s", repo.slug, meta.number, body)
        return PublishResult(False, "dry run")
    await gh(
        "api", f"repos/{repo.slug}/issues/{meta.number}/comments",
        "--input", "-", "--jq", ".html_url", stdin=json.dumps({"body": body}),
    )
    return PublishResult(True, "posted the approval note")


async def request_ci(
    repo: RepoConfig, meta: PrMeta, *, dry_run: bool = False
) -> PublishResult:
    """Ask CI to run, now that the review says the code is worth building.

    The body is the trigger phrase and nothing else — no signature, no marker —
    because whatever listens for it may match the whole comment.
    """
    if dry_run:
        logger.info("DRY %r on %s#%s", repo.ci_phrase, repo.slug, meta.number)
        return PublishResult(False, "dry run")
    await gh(
        "api", f"repos/{repo.slug}/issues/{meta.number}/comments",
        "--input", "-", "--jq", ".html_url", stdin=json.dumps({"body": repo.ci_phrase}),
    )
    return PublishResult(True, f"asked CI to run ({repo.ci_phrase})")


# ----- internals ---------------------------------------------------------


def _assemble(marker: str, label: str, body: str, anchored: Anchored) -> str:
    parts = [
        marker,
        f"{branding.signature()}\n",
        # above the body on purpose: the footer is what truncation eats first
        f"_Once the fixes are in, take the `{label}` label off and I'll take another "
        "pass — no need to re-request the review._\n",
        body.rstrip(),
    ]
    if anchored.leftovers:
        parts.append("\n" + anchored.leftovers)
    if anchored.folded:
        parts.append("\n" + anchored.folded)
    return _truncate("\n".join(parts))


def _truncate(text: str) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= MAX_BYTES:
        return text
    # decode with errors='ignore' drops the multibyte char the cut split in half
    return raw[:MAX_BYTES].decode("utf-8", errors="ignore") + "\n\n_…truncated._\n"


async def _set_label(repo: RepoConfig, pr: int, *, add: bool) -> None:
    # REST on purpose: `gh pr edit` resolves labels over GraphQL, and GraphQL
    # enforcement pools user-wide across every fine-grained PAT — this was the
    # publish path's only non-REST call, and the one that died under quota
    # pressure while everything else landed (2026-09-04). All-REST publishes
    # ride the same bucket as the rest of the sequence.
    if add:
        await gh(
            "api", f"repos/{repo.slug}/issues/{pr}/labels",
            "--input", "-", stdin=json.dumps({"labels": [repo.needs_work_label]}),
        )
    else:
        await gh(
            "api", "-X", "DELETE",
            f"repos/{repo.slug}/issues/{pr}/labels/{quote(repo.needs_work_label, safe='')}",
        )


TRIAGE_MARKER = "<!-- robbie-triage -->"


async def settle_issue(
    repo: RepoConfig,
    issue: IssueMeta,
    *,
    say: str,
    add_label: str = "",
    assignee: tuple[str, ...] = (),
    clears: str = "",
    dry_run: bool = False,
) -> PublishResult:
    """Record a triage decision on the issue and take it out of the queue.

    In that order, and the queue label comes off last. A crash halfway leaves the
    issue where a tick will read it again, which costs a duplicate comment; doing
    it the other way round would drop a bug report silently, and nobody goes
    looking for the one that never came back.

    No close, no edit of the report, no assignee it was not configured with.
    """
    clears = clears or repo.issues.clears
    if dry_run:
        return PublishResult(False, f"dry run: would settle #{issue.number} ({say})")
    body = f"{TRIAGE_MARKER}\n{branding.signature()}\n\n{say}"
    await gh(
        "api", f"repos/{repo.slug}/issues/{issue.number}/comments",
        "--input", "-", stdin=json.dumps({"body": body}),
    )
    if assignee:
        await gh(
            "api", f"repos/{repo.slug}/issues/{issue.number}/assignees",
            "--input", "-", stdin=json.dumps({"assignees": list(assignee)}),
        )
    if add_label:
        await gh(
            "api", f"repos/{repo.slug}/issues/{issue.number}/labels",
            "--input", "-", stdin=json.dumps({"labels": [add_label]}),
        )
    await gh(
        "api", "-X", "DELETE",
        f"repos/{repo.slug}/issues/{issue.number}/labels/{quote(clears, safe='')}",
    )
    return PublishResult(True, say)


async def point_to_fix(
    repo: RepoConfig, issue: IssueMeta, prs: list[str], *, clears: str = "",
    dry_run: bool = False,
) -> PublishResult:
    """Someone already has a pull request closing this issue: link it, assign
    nobody, and take the issue out of the queue."""
    return await settle_issue(
        repo, issue,
        say=f"Already fixed or being fixed in {', '.join(prs)}, so I am leaving this one alone.",
        clears=clears, dry_run=dry_run,
    )


_CARD_QUERY = """
query($org: String!, $board: Int!, $owner: String!, $name: String!, $issue: Int!) {
  organization(login: $org) {
    projectV2(number: $board) {
      id
      field(name: "Status") { ... on ProjectV2SingleSelectField { id options { id name } } }
    }
  }
  repository(owner: $owner, name: $name) { issue(number: $issue) { id } }
}
"""
_ADD_CARD = """
mutation($board: ID!, $issue: ID!) {
  addProjectV2ItemById(input: {projectId: $board, contentId: $issue}) { item { id } }
}
"""
_SET_STATUS = """
mutation($board: ID!, $item: ID!, $field: ID!, $option: String!) {
  updateProjectV2ItemFieldValue(input: {
    projectId: $board, itemId: $item, fieldId: $field, value: {singleSelectOptionId: $option}
  }) { projectV2Item { id } }
}
"""


async def move_card(repo: RepoConfig, issue: IssueMeta, *, dry_run: bool = False) -> PublishResult:
    """Put the issue's card on `issues.board` in `issues.ready_status`.

    Best effort, and never a reason to stop: the labels are the record, the board
    is a view of it. A token without the project permission, a renamed column or
    a deleted board all come back as a failed result for the log, and the triage
    that follows goes ahead.

    Adding an item already on the board returns the one that is there, so this
    is also what puts a card on a board whose auto-add missed it.
    """
    board, status = repo.issues.board, repo.issues.ready_status
    if not board:
        return PublishResult(False, "no board configured")
    if dry_run:
        return PublishResult(False, f"dry run: would move #{issue.number} to {status} on {board}")
    org, number = board.split("/", 1)
    try:
        found = await gh_json(
            "api", "graphql", "-f", f"query={_CARD_QUERY}", "-f", f"org={org}",
            "-F", f"board={number}", "-f", f"owner={repo.owner}", "-f", f"name={repo.name}",
            "-F", f"issue={issue.number}",
        )
        project = found["data"]["organization"]["projectV2"]
        option = next(o["id"] for o in project["field"]["options"] if o["name"] == status)
        added = await gh_json(
            "api", "graphql", "-f", f"query={_ADD_CARD}", "-f", f"board={project['id']}",
            "-f", f"issue={found['data']['repository']['issue']['id']}",
        )
        await gh(
            "api", "graphql", "-f", f"query={_SET_STATUS}", "-f", f"board={project['id']}",
            "-f", f"item={added['data']['addProjectV2ItemById']['item']['id']}",
            "-f", f"field={project['field']['id']}", "-f", f"option={option}",
        )
    except (GhError, KeyError, TypeError, StopIteration) as ex:
        return PublishResult(False, f"could not move #{issue.number} on {board}: {ex}")
    return PublishResult(True, f"#{issue.number} is {status} on {board}")

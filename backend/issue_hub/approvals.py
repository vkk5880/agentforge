"""Approval lookups other services use to authorize guarded changes."""

from backend.contracts.issues import IssueStatus, IssueType
from backend.issue_hub.repository import IssueHubRepository, IssueNotFoundError


async def is_approved_test_change(
    issues: IssueHubRepository, mission_id: str, issue_id: str
) -> bool:
    """A TEST_CHANGE issue authorizes baseline edits only once it is independently RESOLVED."""
    try:
        issue = await issues.get_issue(mission_id, issue_id)
    except IssueNotFoundError:
        return False
    return issue.issue_type is IssueType.TEST_CHANGE and issue.status is IssueStatus.RESOLVED

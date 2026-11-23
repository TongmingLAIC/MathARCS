"""Schema guidance separates proof obligations from validation limits."""

from matharcs.models import CandidateInput
from matharcs.runtime.prompts import milestone_schema


def test_obligation_field_schema_discloses_mathematical_scope_and_empty_list():
    description = CandidateInput.model_json_schema()["properties"]["remaining_obligations"]["description"]
    assert "mathematical proof or original-statement coverage obligations only" in description
    assert "Use [] when none remain" in description
    assert "not a sentence saying none remain" in description
    # The same wording reaches every agent through the milestone schema in its workspace and prompt.
    submitted = milestone_schema()["$defs"]["CandidateInput"]["properties"]["remaining_obligations"]
    assert submitted["description"] == description

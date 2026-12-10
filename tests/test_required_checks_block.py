"""A test that always fails, to check that GitHub blocks a pull request to main (#997)."""


def test_required_checks_block_a_failing_pull_request():
    assert False

"""Tests for the arguments of the endpoint picker command."""

from __future__ import annotations

import pytest

from narwhal.gateway.cli import main


@pytest.mark.parametrize(
    ("argv", "option"),
    [
        ([], "--pod"),
        (["--pod", "r", "--router-port", "0"], "--router-port"),
        (["--pod", "r", "--metrics-port", "x"], "--metrics-port"),
        (["--pod", "r", "--lease-safety-margin", "nan"], "--lease-safety-margin"),
    ],
    ids=["no-pod", "port-0", "port-not-number", "nan-seconds"],
)
def test_an_invalid_argument_exits_with_status_2_naming_the_option(capsys, argv, option):
    with pytest.raises(SystemExit) as excinfo:
        main(argv)

    assert excinfo.value.code == 2
    assert option in capsys.readouterr().err

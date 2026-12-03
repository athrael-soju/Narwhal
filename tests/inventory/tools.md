# `tools/` behaviour inventory

Behaviours of the tools that `make check` or a release runs.

## `tools/maintenance/check_tests.py`

| ID | Behaviour | Boundary | Source |
| --- | --- | --- | --- |
| TLS-001 | A suite that follows every rule passes: `main` returns 0 and writes nothing to stderr. | `check_tests.main` | CONTRIBUTING.md#test-suite-rules |
| TLS-002 | A test module over 400 lines fails, naming the module and its line count. | `check_tests.main` | CONTRIBUTING.md#test-suite-rules |
| TLS-003 | A package whose tests hold more than 0.6 lines per source line fails, naming the package and its budget. | `check_tests.main` | CONTRIBUTING.md#test-suite-rules |
| TLS-004 | A test fails the check when it names no behaviour, or names an ID that no inventory holds or that an inventory retired. | `check_tests.main` | CONTRIBUTING.md#test-suite-rules |
| TLS-005 | A fixture, a helper function or a class in a package's test module fails, naming it. | `check_tests.main` | CONTRIBUTING.md#test-suite-rules |
| TLS-006 | A test module that imports a private name from `narwhal` or `tools` fails, naming the import. | `check_tests.main` | CONTRIBUTING.md#test-suite-rules |
| TLS-007 | Two tests with the same body fail, naming both. | `check_tests.main` | CONTRIBUTING.md#test-suite-rules |
| TLS-008 | A test module directly under `tests/` fails. | `check_tests.main` | CONTRIBUTING.md#test-suite-rules |

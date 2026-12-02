"""Run the contract, flow and characterization cases for every registered engine backend."""

from narwhal.backends import names
from tests.backends import contract_cases

for _name in names():
    globals()[f"{_name.title()}ContractTests"] = type(
        f"{_name.title()}ContractTests", (contract_cases.BackendContract,), {"name": _name}
    )
    globals()[f"{_name.title()}FlowTests"] = type(
        f"{_name.title()}FlowTests", (contract_cases.BackendFlows,), {"name": _name}
    )
    globals()[f"{_name.title()}CharacterizationTests"] = type(
        f"{_name.title()}CharacterizationTests",
        (contract_cases.BackendCharacterization,),
        {"name": _name},
    )
del _name

import pytest

from chain_of_command.config import Settings
from chain_of_command.demo import DemoLLM
from chain_of_command.models import Document
from chain_of_command.orchestrator import Orchestrator
from chain_of_command.store import RunStore


@pytest.fixture
def vendor_docs():
    return [
        Document(id="northwind", title="Northwind Cloud", text="Northwind Cloud charges $40 per user per month. Northwind Cloud is SOC 2 Type II certified."),
        Document(id="bluepeak", title="BluePeak Hosting", text="BluePeak Hosting charges $35 per user per month. BluePeak Hosting holds ISO 27001 certification."),
    ]


@pytest.fixture
def demo_orch():
    return Orchestrator(DemoLLM(), Settings(), RunStore(":memory:"))

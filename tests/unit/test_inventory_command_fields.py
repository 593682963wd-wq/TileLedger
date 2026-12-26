"""每个库存销售命令先拒绝未授权字段。"""

import importlib

import pytest

from apps.core.contracts import BusinessError

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("domain", ["catalog", "purchasing", "inventory", "sales", "delivery"])
def test_all_domain_commands_reject_unknown_fields_before_mutation(domain: str) -> None:
    """无数据库上下文也应先拒绝额外字段，不能忽略篡改意图。"""
    module = importlib.import_module(f"apps.{domain}.services")
    for action, (handler, _) in module.COMMANDS.items():
        with pytest.raises(BusinessError) as error:
            handler(None, {"malicious_owner_override": "untrusted"})
        assert error.value.code == "unknown_fields", action
        assert error.value.status == 422, action

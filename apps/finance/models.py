"""职责：资金流水、唯一费用来源和归属。"""

from django.db import models

from apps.core.models import AppendOnlyModel, StoreModel


class CashAccount(StoreModel):
    """门店经营资金账户；个人代收不混入此余额。"""

    name = models.CharField(max_length=80)
    channel = models.CharField(max_length=20)
    opening_balance = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    balance = models.DecimalField(max_digits=18, decimal_places=2, default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(balance__gte=0), name="cash_nonnegative")
        ]


class ExpenseSource(StoreModel):
    """确认和支付独立；原始费用只在一个来源确认一次。"""

    source_key = models.CharField(max_length=100)
    category = models.CharField(max_length=30)
    description = models.CharField(max_length=250, blank=True)
    amount = models.DecimalField(max_digits=18, decimal_places=2, null=True)
    status = models.CharField(max_length=20, default="pending")
    source_date = models.DateField(null=True)
    business_date = models.DateField()
    paid_amount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    advanced_by = models.CharField(max_length=100, blank=True)
    command_id = models.UUIDField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["store", "source_key"], name="expense_unique_source"),
            models.CheckConstraint(
                condition=models.Q(amount__isnull=True) | models.Q(amount__gte=0),
                name="expense_nonnegative",
            ),
            models.CheckConstraint(
                condition=models.Q(paid_amount__gte=0), name="expense_paid_nonnegative"
            ),
        ]


class ExpenseAllocation(AppendOnlyModel):
    """费用来源到订单的归属，不能再产生费用或现金。"""

    source = models.ForeignKey(ExpenseSource, on_delete=models.PROTECT, related_name="allocations")
    order = models.ForeignKey("sales.SalesOrder", on_delete=models.PROTECT)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    basis_snapshot = models.JSONField(default=dict)
    business_date = models.DateField()
    command_id = models.UUIDField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["source", "order"], name="expense_order_once")
        ]


class MoneyEvent(AppendOnlyModel):
    """追加现金事件；内部转账使用同命令的一正一负两行。"""

    account = models.ForeignKey(CashAccount, on_delete=models.PROTECT, related_name="events")
    kind = models.CharField(max_length=30)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    order = models.ForeignKey("sales.SalesOrder", on_delete=models.PROTECT, null=True)
    expense = models.ForeignKey(ExpenseSource, on_delete=models.PROTECT, null=True)
    payroll = models.ForeignKey("workforce.PayrollPool", on_delete=models.PROTECT, null=True)
    purchase = models.ForeignKey("purchasing.PurchaseOrder", on_delete=models.PROTECT, null=True)
    business_date = models.DateField()
    command_id = models.UUIDField()
    evidence = models.CharField(max_length=250)

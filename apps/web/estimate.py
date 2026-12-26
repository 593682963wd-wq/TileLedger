"""Read-only area and box estimator. All units are explicit."""

from decimal import Decimal

from django import forms

from apps.catalog.calculations import supply_quantity


class EstimateForm(forms.Form):
    demand = forms.DecimalField(
        label="铺贴面积 (m²)", min_value=Decimal("0.01"), max_digits=9, decimal_places=2, initial=35
    )
    loss = forms.DecimalField(
        label="预留损耗 (%)", min_value=0, max_value=100, max_digits=5, decimal_places=2, initial=5
    )
    length = forms.IntegerField(label="砖长 (mm)", min_value=1, max_value=20000, initial=800)
    width = forms.IntegerField(label="砖宽 (mm)", min_value=1, max_value=20000, initial=800)
    box = forms.IntegerField(label="每箱片数", min_value=1, max_value=10000, initial=4)

    def estimate(self) -> dict:
        values = self.cleaned_data
        area = Decimal(values["length"] * values["width"]) / 1_000_000
        args = (values["demand"], area, values["loss"] / 100, values["box"])
        loose = supply_quantity(*args)
        whole = supply_quantity(*args, whole_box=True)
        return {
            "loose": loose,
            "whole": whole,
            "area": format(area.normalize(), "f"),
            "coverage": format(Decimal(whole["supply_area"]).normalize(), "f"),
            "extra": whole["quantity"] - loose["quantity"],
        }

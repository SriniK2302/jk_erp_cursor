from django import template
from django.utils import numberformat

register = template.Library()


@register.filter
def indian_amount(value):
    """1234567.5 -> 12,34,567.50"""
    if value is None or value == "":
        return ""
    return numberformat.format(
        f"{value:.2f}", ".", grouping=(3, 2, 0), thousand_sep=",", force_grouping=True
    )

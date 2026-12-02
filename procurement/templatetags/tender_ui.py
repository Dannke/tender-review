from django import template

from procurement.domain import ACTORS, shown, source_moment

register = template.Library()


@register.filter
def moment(value):
    return shown(source_moment(value) if isinstance(value, str) else value)


@register.filter
def person(value):
    return ACTORS.get(value, ("Find a Tender", ""))[0]


@register.filter
def units(value):
    return str(value).replace(".", ",")


@register.filter
def iso_day(value):
    return ".".join(reversed(value.split("-"))) if value else "—"

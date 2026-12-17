"""The caller's side of the policy context: context.Subscription, Product, User and Operation.

The members are the ones a live gateway compiled on 2026-12-17, with the values it gave for a key with
and without an owner, for a product's, an API's and an all-APIs key, and for no key
(tests/test_live_context_members.py). Anything else is refused when the policy is saved
(app/policy_expr_types.py).
"""

from __future__ import annotations

import datetime
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.apim_expr_dotnet import DateTime

if TYPE_CHECKING:
    from app.config import GatewayConfig, GroupConfig, OperationConfig, ProductConfig, SubscriptionIdentity, UserConfig

# What a record written into the config file by hand, which has no creation date of its own, reports.
_LOADED = datetime.datetime.now(datetime.UTC).replace(microsecond=0)


class ProductStateNamespace:
    Published = "Published"
    NotPublished = "NotPublished"


@dataclass(frozen=True)
class ExpressionNamed:
    """IGroup, and the base of the records with an id and a name."""

    Id: str = ""
    Name: str = ""


@dataclass(frozen=True)
class ExpressionSubscription(ExpressionNamed):
    Key: str = ""
    PrimaryKey: str = ""
    SecondaryKey: str = ""
    CreatedDate: DateTime = DateTime.of(_LOADED)
    StartDate: DateTime | None = None
    EndDate: DateTime | None = None


@dataclass(frozen=True)
class ExpressionProduct(ExpressionNamed):
    State: str = ProductStateNamespace.Published
    ApprovalRequired: bool = False
    SubscriptionRequired: bool = True
    SubscriptionsLimit: int | None = None
    # Always empty on a live gateway, whatever the product holds.
    Apis: tuple[Any, ...] = ()
    Groups: tuple[ExpressionNamed, ...] = ()
    Workspace: Any = None


@dataclass(frozen=True)
class ExpressionIdentity:
    Id: str = ""
    Provider: str = ""


@dataclass(frozen=True)
class ExpressionUser:
    Id: str = ""
    Email: str = ""
    FirstName: str = ""
    LastName: str = ""
    Note: str | None = None
    RegistrationDate: DateTime = DateTime.of(_LOADED)
    Groups: tuple[ExpressionNamed, ...] = ()
    Identities: tuple[ExpressionIdentity, ...] = ()


@dataclass(frozen=True)
class ExpressionOperation(ExpressionNamed):
    Method: str = ""
    UrlTemplate: str = ""


def _date(value: datetime.datetime | None) -> DateTime | None:
    if value is None:
        return None
    utc = value.replace(tzinfo=datetime.UTC) if value.tzinfo is None else value.astimezone(datetime.UTC)
    return DateTime.of(utc)


def _created(value: datetime.datetime | None) -> DateTime:
    return DateTime.of(_LOADED) if value is None else _date(value) or DateTime.of(_LOADED)


def _groups(groups: list[GroupConfig]) -> tuple[ExpressionNamed, ...]:
    return tuple(ExpressionNamed(group.id, group.name) for group in groups)


def subscription_members(
    cfg: GatewayConfig, identity: SubscriptionIdentity, sent_key: str | None
) -> ExpressionSubscription:
    """context.Subscription, whose Key is the one the caller sent, primary or secondary.

    A key known only as an identity has an id and a name.
    """
    record = cfg.subscription.find_by_id(identity.id)
    if record is None:
        return ExpressionSubscription(Id=identity.id, Name=identity.name, Key=sent_key or "")
    return ExpressionSubscription(
        Id=record.id,
        Name=record.name,
        Key=sent_key or record.keys.primary,
        PrimaryKey=record.keys.primary,
        SecondaryKey=record.keys.secondary,
        CreatedDate=_created(record.created_date),
        StartDate=_date(record.start_date),
        EndDate=_date(record.end_date),
    )


def product_members(cfg: GatewayConfig, product_id: str, product: ProductConfig | None) -> ExpressionProduct | None:
    if product is None:
        return None
    return ExpressionProduct(
        Id=product_id,
        Name=product.name,
        State=product.state.name,
        ApprovalRequired=product.approval_required,
        SubscriptionRequired=product.require_subscription,
        SubscriptionsLimit=product.subscriptions_limit,
        Groups=_groups([cfg.groups[group] for group in product.groups if group in cfg.groups]),
    )


def user_members(cfg: GatewayConfig, user: UserConfig | None) -> ExpressionUser | None:
    if user is None:
        return None
    return ExpressionUser(
        Id=user.id,
        Email=user.email or "",
        FirstName=user.first_name or "",
        LastName=user.last_name or "",
        Note=user.note,
        RegistrationDate=_created(user.registration_date),
        Groups=_groups([group for group in cfg.groups.values() if user.id in group.users]),
        Identities=tuple(ExpressionIdentity(item.id, item.provider) for item in user.identities)
        or (ExpressionIdentity(user.email or user.id, "Basic"),),
    )


def operation_members(operation_id: str, operation: OperationConfig | None, method: str) -> ExpressionOperation:
    if operation is None:
        return ExpressionOperation(Id=operation_id, Method=method)
    return ExpressionOperation(operation_id, operation.name, operation.method, operation.url_template)


def members[T](kind: type[T], value: Any) -> T | None:
    """A context object from what the request carries: the object, its members by name, or nothing."""
    if not value:
        return None
    return kind(**value) if isinstance(value, Mapping) else value

"""The validation rules a live gateway applies to a GraphQL query, in its order and its words.

The gateway runs GraphQL.NET. It walks a query as graphql-core does, so these are graphql-core
rules: the ones whose logic agrees are reworded, the others are written out here. Every wording
was recorded on 2026-12-17 and is replayed by tests/test_live_graphql.py.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable
from typing import Any

from graphql import (
    ArgumentNode,
    DirectiveNode,
    DocumentNode,
    EnumValueNode,
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    GraphQLEnumType,
    GraphQLError,
    GraphQLInputObjectType,
    GraphQLList,
    GraphQLNamedType,
    GraphQLNonNull,
    GraphQLSchema,
    InlineFragmentNode,
    IntValueNode,
    Node,
    ObjectValueNode,
    OperationDefinitionNode,
    ValidationRule,
    VariableDefinitionNode,
    do_types_overlap,
    get_named_type,
    is_abstract_type,
    is_composite_type,
    is_input_type,
    is_leaf_type,
    print_ast,
    type_from_ast,
    validate,
)
from graphql.validation import (
    ASTValidationRule,
    FragmentsOnCompositeTypesRule,
    KnownFragmentNamesRule,
    LoneAnonymousOperationRule,
    NoFragmentCyclesRule,
    NoUndefinedVariablesRule,
    OverlappingFieldsCanBeMergedRule,
    UniqueArgumentNamesRule,
    UniqueInputFieldNamesRule,
    UniqueOperationNamesRule,
    UniqueVariableNamesRule,
)

_MOST_SUGGESTIONS = 5


def _edits(left: str, right: str) -> int:
    """Damerau-Levenshtein distance: insertions, deletions, substitutions and swaps of neighbours."""
    before: list[int] = []
    previous = list(range(len(right) + 1))
    for row, a in enumerate(left, 1):
        current = [row]
        for column, b in enumerate(right, 1):
            cost = min(previous[column] + 1, current[-1] + 1, previous[column - 1] + (a != b))
            if row > 1 and column > 1 and a == right[column - 2] and left[row - 2] == b:
                cost = min(cost, before[column - 2] + 1)
            current.append(cost)
        before, previous = previous, current
    return previous[-1]


def suggestions(given: str, options: Iterable[str]) -> list[str]:
    """The options at most half of `given` away, nearest first."""
    distances = {option: _edits(given, option) for option in options}
    near = [option for option, distance in distances.items() if distance <= len(given) // 2]
    return sorted(near, key=distances.__getitem__)


def _quoted_or_list(names: list[str]) -> str:
    quoted = [f"'{name}'" for name in names[:_MOST_SUGGESTIONS]]
    if len(quoted) < 3:
        return " or ".join(quoted)
    return ", ".join(quoted[:-1]) + f", or {quoted[-1]}"


class _Reworded(ValidationRule):
    """Passes on what a graphql-core rule reports, in the gateway's words."""

    wordings: tuple[tuple[str, str], ...] = ()

    def report_error(self, error: GraphQLError) -> None:
        message = error.message
        for pattern, wording in self.wordings:
            message = re.sub(pattern, wording, message)
        super().report_error(GraphQLError(message, error.nodes))


class UniqueOperationNames(_Reworded, UniqueOperationNamesRule):
    wordings = ((r"There can be only one operation named '(.+)'\.", r"There can only be one operation named \1."),)


class SingleRootFieldSubscriptions(ValidationRule):
    def enter_operation_definition(self, node: OperationDefinitionNode, *_: Any) -> None:
        if node.operation.value == "subscription" and len(node.selection_set.selections) > 1:
            name = f"Subscription '{node.name.value}'" if node.name else "Anonymous Subscription"
            self.report_error(GraphQLError(f"{name} must select only one top level field.", node))


class KnownTypeNames(ValidationRule):
    def enter_named_type(self, node: Any, *_: Any) -> None:
        name, known = node.name.value, self.context.schema.type_map
        if name not in known:
            near = suggestions(name, known)
            hint = f" Did you mean {_quoted_or_list(near)}?" if near else ""
            self.report_error(GraphQLError(f"Unknown type {name}.{hint}", node))


class VariablesAreInputTypes(ValidationRule):
    def enter_variable_definition(self, node: VariableDefinitionNode, *_: Any) -> None:
        if not is_input_type(type_from_ast(self.context.schema, node.type)):
            self.report_error(
                GraphQLError(
                    f"Variable '{node.variable.name.value}' cannot be non-input type '{print_ast(node.type)}'.", node
                )
            )


class ScalarLeafs(ValidationRule):
    def enter_field(self, node: FieldNode, *_: Any) -> None:
        type_ = self.context.get_type()
        if type_ is None:
            return
        needed = "" if not is_leaf_type(get_named_type(type_)) else "not "
        if bool(node.selection_set) == bool(needed):
            self.report_error(
                GraphQLError(f"Field {node.name.value} of type {type_} must {needed}have a sub selection", node)
            )


def _types_with_field(schema: GraphQLSchema, parent: Any, field: str) -> list[str]:
    """The types an abstract type can be that have the field, after the interfaces they share, most shared first."""
    if not is_abstract_type(parent):
        return []
    objects = [type_ for type_ in schema.get_possible_types(parent) if field in type_.fields]
    shared = Counter(face.name for type_ in objects for face in type_.interfaces if field in face.fields)
    return [name for name, _ in shared.most_common()] + [type_.name for type_ in objects]


class FieldsOnCorrectType(ValidationRule):
    """Unlike graphql-core's, this reports the fields selected on a scalar or an input type too."""

    def __init__(self, context: Any) -> None:
        super().__init__(context)
        self.parents: list[GraphQLNamedType | None] = []

    def enter_selection_set(self, _node: Any, _key: Any, parent: Any, *_: Any) -> None:
        condition = getattr(parent, "type_condition", None)
        if condition is not None:
            self.parents.append(self.context.schema.get_type(condition.name.value))
        elif isinstance(parent, InlineFragmentNode):
            self.parents.append(self.parents[-1])
        else:
            self.parents.append(get_named_type(self.context.get_type()))

    def leave_selection_set(self, *_: Any) -> None:
        self.parents.pop()

    def enter_field(self, node: FieldNode, *_: Any) -> None:
        parent = self.parents[-1]
        if parent is None or self.context.get_field_def() is not None:
            return
        name = node.name.value
        hint = ""
        if types := _types_with_field(self.context.schema, parent, name):
            hint = f" Did you mean to use an inline fragment on {_quoted_or_list(types)}?"
        elif near := suggestions(name, getattr(parent, "fields", ())):
            hint = f" Did you mean {_quoted_or_list(near)}?"
        self.report_error(GraphQLError(f"Cannot query field '{name}' on type '{parent}'.{hint}", node))


class UniqueFragmentNames(ValidationRule):
    def __init__(self, context: Any) -> None:
        super().__init__(context)
        self.names: set[str] = set()

    def enter_fragment_definition(self, node: FragmentDefinitionNode, *_: Any) -> None:
        name = node.name.value
        if name in self.names:
            self.report_error(GraphQLError(f"There can only be one fragment named '{name}'", node))
        self.names.add(name)


class NoUnusedFragments(ValidationRule):
    """A second fragment of the same name is never the one that is used."""

    def leave_document(self, document: DocumentNode, *_: Any) -> None:
        operations = [node for node in document.definitions if isinstance(node, OperationDefinitionNode)]
        used = {
            fragment.name.value
            for operation in operations
            for fragment in self.context.get_recursively_referenced_fragments(operation)
        }
        for node in document.definitions:
            if isinstance(node, FragmentDefinitionNode):
                if node.name.value not in used:
                    self.report_error(GraphQLError(f"Fragment '{node.name.value}' is never used.", node))
                used.discard(node.name.value)


class PossibleFragmentSpreads(ValidationRule):
    def _check(self, subject: str, condition: Any, parent: Any, node: Node) -> None:
        if condition is None or parent is None or condition is parent:
            return
        schema = self.context.schema
        both = is_composite_type(condition) and is_composite_type(parent)
        if not both or not do_types_overlap(schema, condition, parent):
            self.report_error(
                GraphQLError(
                    f"{subject} cannot be spread here as objects of type '{parent}' can never be of type '{condition}'.",
                    node,
                )
            )

    def enter_inline_fragment(self, node: InlineFragmentNode, *_: Any) -> None:
        if node.type_condition is not None:
            condition = self.context.schema.get_type(node.type_condition.name.value)
            self._check("Fragment", condition, self.context.get_parent_type(), node)

    def enter_fragment_spread(self, node: FragmentSpreadNode, *_: Any) -> None:
        fragment = self.context.get_fragment(node.name.value)
        if fragment is not None:
            condition = self.context.schema.get_type(fragment.type_condition.name.value)
            self._check(f"Fragment '{node.name.value}'", condition, self.context.get_parent_type(), node)


class NoFragmentCycles(_Reworded, NoFragmentCyclesRule):
    wordings = ((r"(?<= via )(.+)\.$", lambda found: found[1].replace("'", "") + "."),)  # ty: ignore[invalid-assignment] - re.sub takes a function too


class NoUnusedVariables(ValidationRule):
    def leave_operation_definition(self, node: OperationDefinitionNode, *_: Any) -> None:
        used = {usage.node.name.value for usage in self.context.get_recursive_variable_usages(node)}
        place = f" in operation '${node.name.value}'" if node.name else ""
        for definition in node.variable_definitions or ():
            name = definition.variable.name.value
            if name not in used:
                self.report_error(GraphQLError(f"Variable '${name}' is never used{place}.", definition))


class UniqueVariableNames(_Reworded, UniqueVariableNamesRule):
    wordings = ((r"variable named '\$(.+)'\.", r"variable named '\1'"),)


def _directive_location(node: Any) -> str:
    if isinstance(node, OperationDefinitionNode):
        return node.operation.value.capitalize()
    return type(node).__name__.removesuffix("Node").replace("ConstDirective", "")


class KnownDirectives(ValidationRule):
    def enter_directive(self, node: DirectiveNode, _key: Any, _parent: Any, _path: Any, ancestors: list[Any]) -> None:
        name = node.name.value
        directive = self.context.schema.get_directive(name)
        if directive is None:
            self.report_error(GraphQLError(f"Unknown directive '{name}'.", node))
            return
        location = _directive_location(ancestors[-2] if isinstance(ancestors[-1], tuple) else ancestors[-1])
        if location.upper() not in {place.name.replace("_", "") for place in directive.locations}:
            self.report_error(GraphQLError(f"Directive '{name}' may not be used on {location}.", node))


class UniqueDirectivesPerLocation(ValidationRule):
    def enter(self, node: Node, *_: Any) -> None:
        directives = getattr(node, "directives", None) or ()
        names = [directive.name.value for directive in directives]
        for directive in directives:
            name = directive.name.value
            if names.count(name) > 1:
                self.report_error(
                    GraphQLError(f"The directive '{name}' can only be used once at this location.", directive)
                )


class KnownArgumentNames(ValidationRule):
    def enter_argument(self, node: ArgumentNode, _key: Any, _parent: Any, _path: Any, ancestors: list[Any]) -> None:
        owner = ancestors[-2] if isinstance(ancestors[-1], tuple) else ancestors[-1]
        if isinstance(owner, DirectiveNode):
            definition, place = self.context.get_directive(), f"directive '{owner.name.value}'"
        else:
            definition = self.context.get_field_def()
            place = f"field '{owner.name.value}' of type '{self.context.get_parent_type()}'"
        if definition is None or node.name.value in definition.args:
            return
        near = suggestions(node.name.value, definition.args)
        hint = f" Did you mean {_quoted_or_list(near)}" if near else ""
        self.report_error(GraphQLError(f"Unknown argument '{node.name.value}' on {place}.{hint}", node))


def _scalar_accepts(name: str, node: Any) -> bool:
    if name == "Int":
        return isinstance(node, IntValueNode) and -(2**31) <= int(node.value) < 2**31
    if name == "Float":
        return node.kind in {"int_value", "float_value"} and math.isfinite(float(node.value))
    kinds = {"String": {"string_value"}, "Boolean": {"boolean_value"}}
    kinds["ID"] = {"int_value", "string_value"}
    return name not in kinds or node.kind in kinds[name]


def _print(node: Node) -> str:
    return re.sub(r"(?<=\{) | (?=\})", "", print_ast(node))


def _object_errors(type_: GraphQLInputObjectType, node: Any) -> list[str]:
    if not isinstance(node, ObjectValueNode):
        return [f"Expected '{type_.name}', found not an object."]
    given = {field.name.value: field.value for field in node.fields}
    errors = [f"In field '{name}': Unknown field." for name in given if name not in type_.fields]
    for name, field in type_.fields.items():
        if name in given:
            errors += _within(f"In field '{name}'", literal_errors(field.type, given[name]))
        elif isinstance(field.type, GraphQLNonNull) and not has_default(field):
            errors.append(f"Missing required field '{name}' of type '{field.type.of_type}'.")
    return errors


def _list_errors(type_: GraphQLList[Any], node: Any) -> list[str]:
    if node.kind != "list_value":
        return literal_errors(type_.of_type, node)
    return [
        error
        for index, item in enumerate(node.values, 1)
        for error in _within(f"In element #{index}", literal_errors(type_.of_type, item))
    ]


def _within(place: str, errors: list[str]) -> list[str]:
    return [f"{place}: [{' '.join(errors)}]"] if errors else []


def has_default(definition: Any) -> bool:
    """Whether an argument or input field has a default, in either of graphql-core's forms of one."""
    from graphql import Undefined

    return definition.default_value is not Undefined or getattr(definition, "default", None) is not None


def literal_errors(type_: Any, node: Any) -> list[str]:
    """Why a value written in the query is not of `type_`; a variable is checked when it is given a value."""
    if node.kind == "variable":
        return []
    required = isinstance(type_, GraphQLNonNull)
    if node.kind == "null_value":
        return [f"Expected '{type_}', found null."] if required else []
    if required:
        return literal_errors(type_.of_type, node)
    if isinstance(type_, GraphQLList):
        return _list_errors(type_, node)
    if isinstance(type_, GraphQLInputObjectType):
        return _object_errors(type_, node)
    if isinstance(type_, GraphQLEnumType):
        accepted = isinstance(node, EnumValueNode) and node.value in type_.values
    else:
        accepted = _scalar_accepts(type_.name, node)
    return [] if accepted else [f"Expected type '{type_.name}', found {_print(node)}."]


class ArgumentsOfCorrectType(ValidationRule):
    def enter_argument(self, node: ArgumentNode, *_: Any) -> None:
        definition = self.context.get_argument()
        if definition is not None and (errors := literal_errors(definition.type, node.value)):
            reasons = " ".join(errors)
            self.report_error(GraphQLError(f"Argument '{node.name.value}' has invalid value. {reasons}", node))


class ProvidedNonNullArguments(ValidationRule):
    def _check(self, definition: Any, node: FieldNode | DirectiveNode, place: str) -> None:
        given = {argument.name.value for argument in node.arguments or ()}
        for name, argument in (definition.args if definition is not None else {}).items():
            if name not in given and isinstance(argument.type, GraphQLNonNull) and not has_default(argument):
                message = f"Argument '{name}' of type '{argument.type}' is required for {place} but not provided."
                self.report_error(GraphQLError(message, node))

    def leave_field(self, node: FieldNode, *_: Any) -> None:
        self._check(self.context.get_field_def(), node, f"field '{node.name.value}'")

    def leave_directive(self, node: DirectiveNode, *_: Any) -> None:
        self._check(self.context.get_directive(), node, f"directive '{node.name.value}'")


class DefaultValuesOfCorrectType(ValidationRule):
    def enter_variable_definition(self, node: VariableDefinitionNode, *_: Any) -> None:
        type_ = type_from_ast(self.context.schema, node.type)
        if node.default_value is None or not is_input_type(type_):
            return
        if errors := literal_errors(type_, node.default_value):
            reasons = " ".join(errors)
            self.report_error(
                GraphQLError(
                    f"Variable '{node.variable.name.value}' of type '{type_}' has invalid default value "
                    f"'{_print(node.default_value)}'. {reasons}",
                    node,
                )
            )


def _fits(given: Any, wanted: Any) -> bool:
    """GraphQL.NET compares types by name, and no list or non-null type has one, so any two lists fit."""
    wrappers = (GraphQLList, GraphQLNonNull)
    wrapped = isinstance(given, wrappers) or isinstance(wanted, wrappers)
    if type(given) is type(wanted) if wrapped else given.name == wanted.name:
        return True
    return isinstance(given, GraphQLNonNull) and _fits(given.of_type, wanted)


class VariablesInAllowedPosition(ValidationRule):
    def leave_operation_definition(self, node: OperationDefinitionNode, *_: Any) -> None:
        declared = {definition.variable.name.value: definition for definition in node.variable_definitions or ()}
        for usage in self.context.get_recursive_variable_usages(node):
            name = usage.node.name.value
            type_ = type_from_ast(self.context.schema, declared[name].type) if name in declared else None
            if type_ is None or usage.type is None:
                continue
            # A variable with a default is never null, so it fits where null is refused.
            defaulted = declared[name].default_value is not None and isinstance(usage.type, GraphQLNonNull)
            wanted = usage.type.of_type if defaulted and not isinstance(type_, GraphQLNonNull) else usage.type
            if not _fits(type_, wanted):
                message = f"Variable '${name}' of type '{type_}' used in position expecting type '{usage.type}'."
                self.report_error(GraphQLError(message, usage.node))


class UniqueInputFieldNames(_Reworded, UniqueInputFieldNamesRule):
    wordings = ((r"input field named '(.+)'\.", r"input field named \1."),)


class OverlappingFieldsCanBeMerged(_Reworded, OverlappingFieldsCanBeMergedRule):
    wordings = (
        (r"^Fields '(\w+)' conflict because", r"Fields \1 conflicts because"),
        (r"(?<!subfields )'([^']+)'(?= (?:and|are)\b|\.|$)", r"\1"),
    )


RULES: tuple[type[ASTValidationRule], ...] = (
    UniqueOperationNames,
    LoneAnonymousOperationRule,
    SingleRootFieldSubscriptions,
    KnownTypeNames,
    FragmentsOnCompositeTypesRule,
    VariablesAreInputTypes,
    ScalarLeafs,
    FieldsOnCorrectType,
    UniqueFragmentNames,
    KnownFragmentNamesRule,
    NoUnusedFragments,
    PossibleFragmentSpreads,
    NoFragmentCycles,
    NoUndefinedVariablesRule,
    NoUnusedVariables,
    UniqueVariableNames,
    KnownDirectives,
    UniqueDirectivesPerLocation,
    KnownArgumentNames,
    UniqueArgumentNamesRule,
    ArgumentsOfCorrectType,
    ProvidedNonNullArguments,
    DefaultValuesOfCorrectType,
    VariablesInAllowedPosition,
    UniqueInputFieldNames,
    OverlappingFieldsCanBeMerged,
)


def broken_rules(schema: GraphQLSchema, document: DocumentNode) -> list[str]:
    """What is wrong with a query, in the order and the words of a live gateway."""
    return [error.message for error in validate(schema, document, RULES, max_errors=10_000)]

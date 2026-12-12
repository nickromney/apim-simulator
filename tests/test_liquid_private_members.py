"""A liquid path reads an object's public members only; a body's own keys may start with an underscore."""

from app import liquid_template
from app.apim_expr import build_expression_context
from app.policy import PolicyRequest


def _render(template: str, variables: dict) -> str:
    return liquid_template.render(liquid_template.parse(template), variables, str)


def _context() -> dict:
    req = PolicyRequest(method="POST", path="/api", headers={"x-a": "1"}, query={}, variables={}, body=b'{"a": 1}')
    context = build_expression_context(req)
    return {"context": {"Request": context.Request, "Response": context.Response}}


def test_a_template_cannot_walk_from_a_message_into_python_internals() -> None:
    probes = [
        "context.Request.Body.__dict__._consume.__globals__.__name__",
        "context.Request.Body.__dict__",
        "context.Request.Body.__class__.__name__",
        "context.Request.Body._consume",
        "context.Request.__class__.__module__",
        "context.Request.Headers.__class__.__name__",
        "context.Response.__class__.__name__",
    ]
    variables = _context()
    for probe in probes:
        assert _render("[{{" + probe + "}}]", variables) == "[]", probe
        assert _render("{% if " + probe + " %}seen{% endif %}", variables) == "", probe


def test_public_members_and_underscore_body_keys_still_render() -> None:
    variables = _context() | {"body": {"_id": "7", "__v": 2, "items": [{"_ref": "x"}]}}
    assert _render("{{context.Request.Method}}", variables) == "POST"
    assert _render("{{body._id}}/{{body.__v}}/{{body.items[0]._ref}}", variables) == "7/2/x"

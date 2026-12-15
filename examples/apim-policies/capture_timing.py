"""Record what a live APIM does over time: wait races, chunking, HTTP versions, Expect, bodiless replies.

    capture_timing.py <out.json> [group ...]   # groups: wait tie hold forward stream outbound version continue bodiless

Needs what `azure_target.py` describes, with `capture_backend.py` running where
the gateway can reach it:

    AZURE_APIM_BACKEND_URL   its port 18090, as the gateway reaches it
    CAPTURE_CONTROL          its control port, as this machine reaches it (http://127.0.0.1:18091)
    CAPTURE_TLS_BACKENDS     optional, for `version`: name=https://address pairs, comma separated

Calls are raw TLS rather than httpx, so each part of a reply is seen as it
arrives and a caller can hang up. The output names the service and its
addresses: scrub it before it goes anywhere public. Everything created is
called sim-next* and is deleted at the end.
"""

from __future__ import annotations

import json
import os
import socket
import ssl
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit
from xml.sax.saxutils import escape

import httpx
from azure_target import Arm

BACKEND = os.environ["AZURE_APIM_BACKEND_URL"].rstrip("/")
CONTROL = os.environ.get("CAPTURE_CONTROL", "http://127.0.0.1:18091").rstrip("/")
GATEWAY = urlsplit(os.environ["AZURE_APIM_GATEWAY_URL"])
API = "sim-next"
API_POLICY = (
    "<policies><inbound /><backend><forward-request /></backend><outbound /><on-error><set-body>"
    '@(new JObject(new JProperty("Source", context.LastError.Source), new JProperty("Reason", context.LastError.Reason), '
    'new JProperty("Message", context.LastError.Message), new JProperty("Section", context.LastError.Section), '
    'new JProperty("Status", context.Response.StatusCode)).ToString())'
    "</set-body></on-error></policies>"
)


def send(name: str, query: str, timeout: int = 20, ignore: str = "false") -> str:
    return (
        f'<send-request mode="new" response-variable-name="{name}" timeout="{timeout}" ignore-error="{ignore}">'
        f"<set-url>{BACKEND}/echo?v={name}&amp;{escape(query)}</set-url><set-method>GET</set-method></send-request>"
    )


def wait(how: str, *children: str) -> str:
    return f'<wait for="{escape(how, {chr(34): "&quot;"})}">{"".join(children)}</wait>'


def shown(*names: str) -> str:
    return " + ".join(
        f'"{name}=" + (context.Variables.ContainsKey("{name}") ? '
        f'(context.Variables.GetValueOrDefault<IResponse>("{name}") == null ? "null" : '
        f'context.Variables.GetValueOrDefault<IResponse>("{name}").StatusCode.ToString()) : "-") + " "'
        for name in names
    )


def answer(*names: str) -> str:
    return f'<return-response><set-status code="200" reason="OK" /><set-body>@({shown(*names)})</set-body></return-response>'


def document(inbound: str = "", backend: str = "<base />", outbound: str = "") -> str:
    return (
        f"<policies><inbound><base />{inbound}</inbound><backend>{backend}</backend>"
        f"<outbound><base />{outbound}</outbound><on-error><base /></on-error></policies>"
    )


def seen_outbound(*names: str) -> str:
    return f'<set-header name="X-Vars" exists-action="override"><value>@({shown(*names)})</value></set-header>'


Operations = dict[str, tuple[str, str, list[dict]]]  # name -> method, policy, calls
LATE = send("late", "d=2500")
ONCE: list[dict] = [{}]


def waits() -> Operations:
    """Which child decides a for="any", and what `for` may say."""
    ok, bad = send("ok", ""), send("bad", "hold=1", timeout=1)
    made: Operations = {}
    for name, children in {"ok_bad": (ok, bad), "bad_ok": (bad, ok)}.items():
        made[name] = ("GET", document(wait("any", *children) + answer("ok", "bad")), ONCE * 3)
        # Something slow follows, so the abandoned child has time to fail before the request ends.
        made[name + "_late"] = ("GET", document(wait("any", *children) + LATE + answer("ok", "bad", "late")), ONCE * 3)
    for delay in (900, 950, 980, 1000, 1020, 1050):
        near = send("ok", f"d={delay}")
        made[f"near_{delay}"] = ("GET", document(wait("any", near, bad) + answer("ok", "bad")), ONCE * 6)
    slow, quick = send("slow", "d=2000"), send("quick", "d=300")
    literals = {how: how for how in ("All", "ANY", "Any", "ALL", "some")}
    for label, how in {**literals, "expr_Any": '@("Any")', "expr_some": '@("some")'}.items():
        made[f"for_{label}"] = ("GET", document(wait(how, slow, quick) + answer("slow", "quick")), ONCE)
    return made


def ties() -> Operations:
    a, b = send("a", ""), send("b", "")
    return {
        "tie_ab": ("GET", document(wait("any", a, b) + answer("a", "b")), ONCE * 12),
        "tie_ba": ("GET", document(wait("any", b, a) + answer("a", "b")), ONCE * 12),
        "tie_ab_late": ("GET", document(wait("any", a, b) + LATE + answer("a", "b")), ONCE * 6),
    }


def holds() -> Operations:
    """The caller hangs up. Run this group from inside the gateway's network: a tunnel delays the close."""
    held = send("a", "hold=1", 50), send("b", "hold=1", 50)
    gone = {"hang_up_after": 1.0, "then": 6}
    return {
        "hold_any": ("GET", document(wait("any", *held) + answer("a", "b")), [gone] * 2),
        "hold_all": ("GET", document(wait("all", *held) + answer("a", "b")), [gone] * 2),
        "hold_send": ("GET", document(held[0] + answer("a")), [gone]),
        "hold_forward": ("GET", document(), [{**gone, "query": "?hold=1"}]),
    }


def forwards() -> Operations:
    """forward-request and send-request side by side in the backend section."""
    quick, forward = send("quick", "d=300"), "<forward-request />"
    calls = [{"query": "?d=2000"}] * 3 + [{"query": "?d=0"}] * 3
    return {
        f"{how}_{label}": ("GET", document(backend=wait(how, *children), outbound=seen_outbound("quick")), calls)
        for how in ("any", "all")
        for label, children in {"fwd_first": (forward, quick), "send_first": (quick, forward)}.items()
    }


def versions() -> Operations:
    made: Operations = {}
    for name in [*tls_backends(), "plain"]:
        select = "" if name == "plain" else f'<set-backend-service backend-id="sim-next-{name}" />'
        for version in ("", "1", "2", "2or1"):
            attribute = f' http-version="{version}"' if version else ""
            policy = document(select, f"<forward-request{attribute} />")
            made[f"{name}_{version or 'unset'}"] = ("GET", policy, ONCE * 2)
    return made


def streams() -> Operations:
    kinds = ("text/plain", "text/event-stream")
    shapes = [f"?parts=16&size=4096&gap=500&ct={kind}{framing}" for kind in kinds for framing in ("", "&cl=1")]
    shapes += [f"?parts=8&size=100&gap=500&ct={kind}" for kind in reversed(kinds)]
    calls = [{"query": shape} for shape in shapes]
    attributes = {"unset": "", "true": ' buffer-response="true"', "false": ' buffer-response="false"'}
    return {
        f"buffer_{label}": ("GET", document(backend=f"<forward-request{attribute} />"), calls)
        for label, attribute in attributes.items()
    }


def set_out(value: str) -> str:
    return f'<set-header name="X-Out" exists-action="override"><value>{value}</value></set-header>'


def outbounds() -> Operations:
    """What an outbound policy does to a reply still arriving, and a backend that hangs up half way through one."""
    paced = "?parts=6&size=100&gap=500&ct=text/plain"
    read = "context.Response.Body.As<string>("
    policies = {
        "header": set_out("1"),
        "status": set_out("@(context.Response.StatusCode.ToString())"),
        "read": set_out(f"@({read}preserveContent: true).Length.ToString())"),
        "unread": '<choose><when condition="@(context.Response.StatusCode == 500)">'
        f"<set-body>@({read}))</set-body></when></choose>",
        "set_body": f'<set-body>@({read}).Replace("a", "A"))</set-body>',
        "find": '<find-and-replace from="a" to="A" />',
    }
    made: Operations = {
        f"out_{label}": ("GET", document(outbound=policy), [{"query": paced}]) for label, policy in policies.items()
    }
    lookup = '<cache-lookup vary-by-developer="false" vary-by-developer-groups="false" />'
    made["out_store"] = ("GET", document(lookup, outbound='<cache-store duration="30" />'), [{"query": paced}])
    failing = document(backend='<forward-request fail-on-error-status-code="true" />')
    made["out_fail"] = ("GET", failing, [{"query": paced}, {"query": paced + "&st=500%20Broken"}])
    for value in ("true", "false"):
        policy = document(backend=f'<forward-request buffer-response="{value}" />')
        made[f"drop_{value}"] = ("GET", policy, [{"query": paced + "&drop=3"}, {"query": paced + "&drop=3&cl=1"}])
    return made


def expects() -> Operations:
    calls = [
        {"query": query, "body": "0123456789", "headers": headers}
        for query in ("?d=5000", "?d=5000&c100=1000")
        for headers in ({"Expect": "100-continue"}, {})
    ]
    attributes = {
        "unset": "",
        "ct2": ' continue-timeout="2"',
        "ct2_stream": ' continue-timeout="2" buffer-request-body="false"',
        "ct2_buffer": ' continue-timeout="2" buffer-request-body="true"',
    }
    return {
        label: ("POST", document(backend=f"<forward-request{attribute} />"), calls)
        for label, attribute in attributes.items()
    }


def bodiless() -> Operations:
    typed = '<set-header name="Content-Type" exists-action="override"><value>text/plain</value></set-header>'
    encoded = '<set-header name="Content-Encoding" exists-action="override"><value>gzip</value></set-header>'
    cases = [
        {"query": f"?st={status}&ct=text/plain{extra}"}
        for status in ("304%20Not%20Modified", "204%20No%20Content", "200%20OK")
        for extra in ("", "&rh=Content-Encoding:%20gzip")
    ]
    made: Operations = {}
    for method in ("HEAD", "GET"):
        made[f"relay_{method}"] = (method, document(), cases)
        for status, reason in (("204", "No Content"), ("304", "Not Modified")):
            own = f'<set-status code="{status}" reason="{reason}" />{typed}{encoded}'
            made[f"own_{status}_{method}"] = (method, document(f"<return-response>{own}</return-response>"), ONCE)
    return made


GROUPS = {
    "wait": waits,
    "tie": ties,
    "hold": holds,
    "forward": forwards,
    "version": versions,
    "stream": streams,
    "outbound": outbounds,
    "continue": expects,
    "bodiless": bodiless,
}


def tls_backends() -> dict[str, str]:
    given = os.environ.get("CAPTURE_TLS_BACKENDS", "").split(",")
    return dict(pair.split("=", 1) for pair in given if pair)


def control(path: str) -> dict:
    """One control call, with the clocks' difference so both logs share this machine's time."""
    before = time.time()
    reply = httpx.get(CONTROL + path, timeout=20, trust_env=False).json()
    return {**reply, "ahead": reply["now"] - (before + time.time()) / 2}


def exchange(method: str, path: str, spec: dict) -> dict:
    """One call on its own connection; every read is noted with the time it took to arrive."""
    host = GATEWAY.hostname or ""
    address = os.environ.get("AZURE_APIM_RESOLVE_TO") or host
    raw = socket.create_connection((address, GATEWAY.port or 443), timeout=70)
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    body = spec.get("body", "").encode()
    headers = {"Host": host, **spec.get("headers", {}), "Connection": "close"}
    if body:
        headers["Content-Length"] = str(len(body))
    reads: list[list] = []
    got = b""
    with ssl.create_default_context().wrap_socket(raw, server_hostname=host) as stream:
        started = time.time()
        head = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
        stream.sendall(f"{method} {path} HTTP/1.1\r\n{head}\r\n".encode() + (b"" if "Expect" in headers else body))
        if "hang_up_after" in spec:
            time.sleep(spec["hang_up_after"])
            return {"started": started, "hung_up_at": time.time()}
        while True:
            data = stream.recv(65536)
            if not data:
                break
            reads.append([round(time.time() - started, 3), len(data)])
            got += data
            if "Expect" in headers and body and (got.startswith(b"HTTP/1.1 100") or not got.startswith(b"HTTP/1.1 1")):
                stream.sendall(body)
                body = b""
    return {"started": started, "reads": reads, **parsed(got)}


def parsed(got: bytes) -> dict:
    """The final reply in what was read, with its chunk sizes if it was chunked."""
    while got.startswith(b"HTTP/1.1 1"):
        got = got.partition(b"\r\n\r\n")[2]
    top, _, rest = got.partition(b"\r\n\r\n")
    status, *lines = top.decode("latin1").split("\r\n")
    headers = [[name, value.strip()] for name, _, value in (line.partition(":") for line in lines)]
    chunks = None
    if any(name.lower() == "transfer-encoding" for name, _ in headers):
        chunks, rest = unchunked(rest)
    text = rest.decode("latin1")
    return {
        "status": int(status.split(" ")[1]),
        "reason": status.split(" ", 2)[2],
        "reply_headers": headers,
        "chunks": chunks,
        "reply": text if len(text) < 2000 else f"<{len(text)} bytes>",
    }


def unchunked(rest: bytes) -> tuple[list[int], bytes]:
    sizes, plain = [], b""
    while rest and (size := int(rest.split(b"\r\n", 1)[0] or b"0", 16)):
        rest = rest.split(b"\r\n", 1)[1]
        sizes.append(size)
        plain, rest = plain + rest[:size], rest[size + 2 :]
    return sizes, plain


def record(method: str, name: str, spec: dict) -> dict:
    control("/log")
    path = f"/{API}/{name}/echo{spec.get('query', '')}"
    got = exchange(method, path, spec)
    time.sleep(spec.get("then", 0.5))
    noted = control("/log")
    released = None
    if any("finished_at" not in entry and "closed_by_peer_at" not in entry for entry in noted["log"]):
        released = time.time() - got["started"]
        time.sleep(0 if "hang_up_after" not in spec else 4)
        control("/release")
        time.sleep(0.5)
    zero = got.pop("started") + noted["ahead"]
    entries = []
    for entry in noted["log"]:
        row = {key: round(value - zero, 3) for key, value in entry.items() if isinstance(value, float)}
        row |= {key: [[round(at - zero, 3), size] for at, size in entry["body_at"]] for key in ["body_at"]}
        if "sent_at" in entry:
            row["sent_at"] = [round(at - zero, 3) for at in entry["sent_at"]]
        entries.append({"head": entry["head"], "body": entry["body"], **row, "ended": entry.get("ended")})
    if "hung_up_at" in got:
        got["hung_up_at"] = round(got["hung_up_at"] + noted["ahead"] - zero, 3)
    return {
        "operation": name,
        "method": method,
        "path": path,
        "sent": spec,
        **got,
        "open_at": released,
        "backend": entries,
    }


def create(arm: Arm, groups: dict[str, Operations], made: list[str], result: dict) -> list[tuple[str, str, list[dict]]]:
    """The API and an operation per scenario; returns the calls to make to those the service accepted."""
    for name, url in tls_backends().items() if "version" in groups else ():
        tls = {"validateCertificateChain": False, "validateCertificateName": False}
        arm.put(f"/backends/sim-next-{name}", {"properties": {"protocol": "http", "url": url, "tls": tls}})
        made.append(f"/backends/sim-next-{name}")
    properties = {"displayName": API, "path": API, "protocols": ["https"], "serviceUrl": BACKEND}
    arm.put(f"/apis/{API}", {"properties": {**properties, "subscriptionRequired": False}})
    arm.put(f"/apis/{API}/policies/policy", {"properties": {"format": "rawxml", "value": API_POLICY}})
    ready = []
    for group, operations in groups.items():
        for name, (method, policy, calls) in operations.items():
            path, template = f"/apis/{API}/operations/{name}", f"/{name}/*"
            arm.put(path, {"properties": {"displayName": name, "method": method, "urlTemplate": template}})
            body = {"properties": {"format": "rawxml", "value": policy}}
            saved = arm.call("PUT", path + "/policies/policy", body, ok=(400,))
            if saved.is_error:
                result["refused"].append({"operation": name, "policy": policy, "refusal": saved.json()["error"]})
                continue
            result["operations"][name] = {"group": group, "method": method, "template": template, "policy": policy}
            ready.append((method, name, calls))
    return ready


def main(out: Path, wanted: list[str]) -> None:
    arm = Arm()
    result: dict = {"operations": {}, "refused": [], "calls": []}
    made: list[str] = []
    try:
        ready = create(arm, {name: GROUPS[name]() for name in wanted or GROUPS}, made, result)
        time.sleep(20)
        for method, name, spec in ((method, name, spec) for method, name, calls in ready for spec in calls):
            try:
                row = record(method, name, spec)
            except (OSError, ValueError, IndexError, httpx.HTTPError) as error:
                row = {"operation": name, "sent": spec, "failed": f"{type(error).__name__}: {error}"}
            result["calls"].append(row)
            out.write_text(json.dumps(result, indent=1))
    finally:
        arm.delete(f"/apis/{API}", params={"deleteRevisions": "true"})
        for path in made:
            arm.delete(path)
        out.write_text(json.dumps(result, indent=1))


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2:])

//! Policy XML, parsed once into steps. This slice supports literal values
//! only: an `@(...)` expression is refused when the configuration loads.
use std::time::Duration;

#[derive(Default)]
pub struct Policies {
    pub inbound: Vec<Step>,
    pub outbound: Vec<Step>,
}

pub enum Step {
    SetHeader { name: String, value: Option<String>, skip_existing: bool },
    /// `pair` is the `name=value` to add, or nothing when the parameter is deleted.
    SetQueryParameter { name: String, pair: Option<String> },
    RewriteUri { template: String },
    RateLimit { calls: u32, period: Duration },
    ReturnResponse(Reply),
}

#[derive(Clone)]
pub struct Reply {
    pub status: u16,
    pub headers: Vec<(String, String)>,
    pub body: String,
}

type Node<'a> = roxmltree::Node<'a, 'a>;

impl Policies {
    pub fn parse(xml: &str) -> Result<Self, String> {
        if xml.contains("@(") || xml.contains("@{") {
            return Err("policy expressions are not supported by this prototype".into());
        }
        let document = roxmltree::Document::parse(xml).map_err(|error| error.to_string())?;
        let section = |name: &str| -> Result<Vec<Step>, String> {
            children(document.root_element())
                .filter(|node| node.has_tag_name(name))
                .flat_map(children)
                .filter(|node| !node.has_tag_name("base"))
                .map(step)
                .collect()
        };

        Ok(Self { inbound: section("inbound")?, outbound: section("outbound")? })
    }
}

fn children<'a>(node: Node<'a>) -> impl Iterator<Item = Node<'a>> {
    node.children().filter(roxmltree::Node::is_element)
}

fn attribute(node: Node, name: &str) -> Result<String, String> {
    node.attribute(name)
        .map(str::to_owned)
        .ok_or_else(|| format!("<{}> needs a {name} attribute", node.tag_name().name()))
}

fn value(node: Node) -> Option<String> {
    children(node).find(|child| child.has_tag_name("value")).map(|child| child.text().unwrap_or_default().to_owned())
}

fn step(node: Node) -> Result<Step, String> {
    let delete = node.attribute("exists-action") == Some("delete");

    Ok(match node.tag_name().name() {
        "set-header" => Step::SetHeader {
            name: attribute(node, "name")?,
            value: value(node).filter(|_| !delete),
            skip_existing: node.attribute("exists-action") == Some("skip"),
        },
        "set-query-parameter" => {
            let name = attribute(node, "name")?;
            let pair = value(node).filter(|_| !delete).map(|value| format!("{name}={value}"));
            Step::SetQueryParameter { name, pair }
        }
        "rewrite-uri" => Step::RewriteUri { template: attribute(node, "template")? },
        "rate-limit" => Step::RateLimit {
            calls: attribute(node, "calls")?.parse().map_err(|_| "rate-limit calls must be a number")?,
            period: Duration::from_secs(
                attribute(node, "renewal-period")?.parse().map_err(|_| "rate-limit renewal-period must be a number")?,
            ),
        },
        "return-response" => Step::ReturnResponse(reply(node)?),
        other => return Err(format!("<{other}> is not supported by this prototype")),
    })
}

fn reply(node: Node) -> Result<Reply, String> {
    let mut reply = Reply { status: 200, headers: Vec::new(), body: String::new() };

    for child in children(node) {
        match child.tag_name().name() {
            "set-status" => reply.status = attribute(child, "code")?.parse().map_err(|_| "set-status code must be a number")?,
            "set-header" => reply.headers.push((attribute(child, "name")?, value(child).unwrap_or_default())),
            "set-body" => reply.body = child.text().unwrap_or_default().to_owned(),
            other => return Err(format!("<{other}> is not supported inside return-response")),
        }
    }

    Ok(reply)
}

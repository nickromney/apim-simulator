use laravel::http::client;
use laravel::http::header::HeaderName;
use laravel::http::{HeaderMap, HeaderValue, StatusCode};
use laravel::prelude::*;
use laravel::rate_limit::{self, Limit};

use crate::gateway::{Config, Gateway, Reply, Step};

/// Headers that belong to one connection and are never forwarded.
const HOP_BY_HOP: [&str; 10] = [
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
];

/// Takes a request through the gateway: find the API and operation, check the
/// subscription key, run inbound policies, call the backend, run outbound
/// policies.
pub async fn handle(gateway: Inject<Gateway>, request: Request) -> laravel::Result<Response> {
    let config = &gateway.config;
    let Some((api_id, api, rest)) = config.api_for(request.path()) else {
        return Ok(error(404, "Resource not found"));
    };
    if api.operation_for(request.method().as_str(), rest).is_none() {
        return Ok(error(404, "Resource not found"));
    }

    // The query stays as the client wrote it, so nothing is re-encoded on the way through.
    let mut query: Vec<&str> = request.uri().query().unwrap_or_default().split('&').filter(|pair| !pair.is_empty()).collect();
    let key = subscription_key(config, &request, &query);
    let subscription = key.as_deref().and_then(|key| config.subscription_for(key));
    if config.requires_subscription(api) {
        let Some(subscription) = subscription else {
            return Ok(access_denied(&request, &api.path, key.is_some()));
        };
        if !subscription.products.iter().any(|product| api.products.contains(product)) {
            return Ok(access_denied(&request, &api.path, true));
        }
    }

    let mut headers = forwardable(request.headers());
    if let Ok(ip) = HeaderValue::from_str(&request.ip().to_string()) {
        headers.append("x-forwarded-for", ip);
    }
    let mut path = format!("{}{rest}", api.upstream_path_prefix);

    for step in &api.policies.inbound {
        match step {
            Step::SetHeader { name, value, skip_existing } => set_header(&mut headers, name, value.as_deref(), *skip_existing),
            Step::SetQueryParameter { name, pair } => {
                query.retain(|existing| parameter_name(existing) != name);
                query.extend(pair.as_deref());
            }
            Step::RewriteUri { template } => path = format!("{}{template}", api.upstream_path_prefix),
            Step::RateLimit { calls, period } => {
                let caller = subscription.map_or_else(|| request.ip().to_string(), |subscription| subscription.id.clone());
                if rate_limit::attempt(&format!("{api_id}:{caller}"), Limit::per(*calls, *period)).await?.is_err() {
                    return Ok(error(429, "Rate limit is exceeded."));
                }
            }
            Step::ReturnResponse(reply) => return Ok(respond(reply)),
        }
    }

    let query = if query.is_empty() { String::new() } else { format!("?{}", query.join("&")) };
    let mut upstream = client::request(request.method().clone(), format!("{}{path}{query}", api.upstream_base_url))
        .headers(headers.iter().filter_map(|(name, value)| Some((name.as_str(), value.to_str().ok()?))));
    if let Some(body) = request.content().filter(|body| !body.is_empty()) {
        upstream = upstream.body(body.clone(), request.header("content-type").unwrap_or("application/octet-stream"));
    }
    let Ok(answer) = upstream.send().await else {
        return Ok(error(500, "Internal server error"));
    };

    let mut headers = forwardable(answer.headers());
    for step in &api.policies.outbound {
        if let Step::SetHeader { name, value, skip_existing } = step {
            set_header(&mut headers, name, value.as_deref(), *skip_existing);
        }
    }

    let mut response = Response::new(answer.bytes().clone()).with_status(answer.status());
    *response.headers_mut() = headers;
    Ok(response)
}

fn parameter_name(pair: &str) -> &str {
    pair.split('=').next().unwrap_or_default()
}

fn subscription_key(config: &Config, request: &Request, query: &[&str]) -> Option<String> {
    let settings = &config.subscription;
    let header = settings.header_names.iter().find_map(|name| request.header(name.as_str()));
    let parameter = || {
        let named = |name: &String| query.iter().find(|pair| parameter_name(pair).eq_ignore_ascii_case(name));
        settings.query_param_names.iter().find_map(named).and_then(|pair| pair.split_once('=')).map(|(_, value)| value)
    };

    header.or_else(parameter).map(str::to_owned)
}

fn forwardable(headers: &HeaderMap) -> HeaderMap {
    headers
        .iter()
        .filter(|(name, _)| !HOP_BY_HOP.contains(&name.as_str()))
        .map(|(name, value)| (name.clone(), value.clone()))
        .collect()
}

fn set_header(headers: &mut HeaderMap, name: &str, value: Option<&str>, skip_existing: bool) {
    let Ok(name) = HeaderName::try_from(name) else { return };

    match value.map(HeaderValue::from_str) {
        None => drop(headers.remove(name)),
        Some(Ok(value)) if !(skip_existing && headers.contains_key(&name)) => drop(headers.insert(name, value)),
        Some(_) => {}
    }
}

fn respond(reply: &Reply) -> Response {
    let mut response = Response::new(reply.body.clone()).with_status(reply.status);
    for (name, value) in &reply.headers {
        set_header(response.headers_mut(), name, Some(value), false);
    }
    response
}

/// The JSON body a live APIM gateway sends for its own refusals, with its spacing.
fn error(status: u16, message: &str) -> Response {
    Response::new(format!(r#"{{ "statusCode": {status}, "message": "{message}" }}"#))
        .with_status(status)
        .with_header("content-type", "application/json")
}

fn access_denied(request: &Request, api_path: &str, key_given: bool) -> Response {
    let (problem, advice) = if key_given {
        ("invalid subscription key", "Make sure to provide a valid key for an active subscription.")
    } else {
        ("missing subscription key", "Make sure to include subscription key when making requests to an API.")
    };

    error(StatusCode::UNAUTHORIZED.as_u16(), &format!("Access denied due to {problem}. {advice}"))
        .with_header(
            "www-authenticate",
            format!(r#"AzureApiManagementKey realm="{}/{api_path}",name="Ocp-Apim-Subscription-Key",type="header""#, request.origin()),
        )
}
